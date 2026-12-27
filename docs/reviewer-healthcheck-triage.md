# Agent PR Review Healthcheck Triage

Canonical, fleet-wide — this applies to every repo that shares a self-hosted runner pool, because the reviewer CLIs live on the runner host, not in any one repo.

When `Agent PR Review` fails with

```
[agent-review] healthcheck FAIL — no installed reviewer CLI is healthy
```

do not just rerun the workflow. That retries the same broken runner state.

The canonical reviewer cascade (operator directive 2026-09-22) is `codex` → `grok` → `claude` → `claude2` → `claude3` → `claude4` (the operator removed `codex2`, a second ChatGPT account, on 2026-10-28). `claude2`–`claude4` are further Claude subscriptions (`CLAUDE_CODE_OAUTH_TOKEN_FALLBACK`, `_FALLBACK2`, `_FALLBACK3`). A rung whose credential is absent is skipped with a line naming the variable. The healthcheck fails only when every installed engine is unhealthy, so triage each engine on the runner host itself.

## Diagnostic sequence

1. Confirm which machine the runner is: `ps aux | grep Runner.Listener` on the suspected host.
2. Run the exact reviewer healthcheck locally on that host: `bash scripts/agent-review.sh --healthcheck`.
3. If `codex` reports `failed to record rollout items: thread ... not found`, treat it as a wrapper symptom. Ping Codex directly and read the preceding real error:
   ```bash
   set -o pipefail
   echo ping | codex exec --dangerously-bypass-approvals-and-sandbox -m gpt-5.5 'reply pong' 2>&1 | tail -10
   ```
   Common causes are usage-limit exhaustion or an expired login.
   A `codex` line reading `QUOTA-REFUSED … (used X%, headroom Y%, threshold Z%)` or `WEEKLY-HEADROOM-UNPROVABLE …` did not come from the CLI at all: the rung was skipped BEFORE `codex` ran — see "Codex weekly-headroom gate" below.
4. If `claude` is logged out on the runner, remember that Claude Code credentials are stored in the macOS Keychain. LaunchAgent runners run in a separate security session and cannot read the interactive Keychain entry. Run `claude setup-token` once from the interactive user session; do not use `claude /login` as the runner fix — its credential lands where the LaunchAgent session cannot read it.
5. If EVERY claude rung (`claude`/`claude2`/`claude3`/`claude4`) fails with `api_error_status: 429` and `duration_api_ms: 0` — or the job log's `result` field reads `"You've hit your weekly limit · resets …"` — that is each subscription's own WEEKLY usage limit, not an auth failure and not a runner defect. Diagnose per token, WITHOUT ever printing it: `v=$(grep '^KEY=' .env | cut -d= -f2-); (cd /tmp && CLAUDE_CODE_OAUTH_TOKEN="$v" claude -p "reply pong")` — it prints either `pong` or the subscription's reset time; run it once per fallback key to find which subscription still has budget.
   **Trap**: running `bash scripts/agent-review.sh --healthcheck` from an interactive operator shell reports `claude2`/`claude3`/`claude4` as unavailable, one line per rung, printed by `reviewer_probe_credentials_available` (`printf '%s: unavailable -- %s.\n'`) with the reason from `reviewer_credentials_unavailable_reason`, e.g. `claude2: unavailable -- CLAUDE_CODE_OAUTH_TOKEN_FALLBACK is unset or empty; refusing to reuse another subscription.` (`claude3` names `CLAUDE_CODE_OAUTH_TOKEN_FALLBACK2`, `claude4` names `CLAUDE_CODE_OAUTH_TOKEN_FALLBACK3`). The healthcheck counts each as a FAILED probe, not a skip. That means only that the INTERACTIVE SHELL doesn't export those fallback variables — it says nothing about the CI runner host. Do not conclude the tokens are unset, and do not re-provision credentials, from that output alone; check whether the runner host's own `.env` carries them, not the operator shell.
6. When a whole engine family is out (e.g. codex is quota-exhausted and a paid engine like grok returns HTTP 402 billing-exhausted) but another rung is healthy, the healthcheck still PASSES and no action is needed for correctness: `run_healthcheck_mode` in `scripts/agent-review.sh` marks the run healthy as soon as ANY single probe succeeds (`if wait "${healthcheck_pids[$index]}"; then any_healthy=1`), logs `healthcheck PASS — at least one reviewer CLI is responsive`, and the cascade then falls through the dead rungs on its own, recording each one under `Reviewer Diagnostics` and naming the rung that actually reviewed in `Used reviewer`. The healthcheck FAILS only when every installed probe fails (step 8). Narrowing `AGENT_REVIEW_REVIEWERS`/`AGENT_REVIEW_PRIMARY` to the healthy engines is an OPTIONAL optimisation, worth it only when a dead rung fails SLOWLY (runs to its per-reviewer timeout instead of returning a quota error at once) and so eats into the cascade's shared `AGENT_REVIEW_TOTAL_TIMEOUT_SECONDS` budget. If you do narrow, do it deliberately, recording the PRIOR values first so they can be restored the moment quota or billing recovers:
   ```bash
   # record the prior values before changing anything (a variable that is not
   # set means the default cascade: restore it by deleting, not by setting):
   gh variable get AGENT_REVIEW_REVIEWERS
   gh variable get AGENT_REVIEW_PRIMARY
   # then narrow:
   gh variable set AGENT_REVIEW_REVIEWERS --body "claude,claude2,claude3,claude4"
   gh variable set AGENT_REVIEW_PRIMARY --body claude
   # once the missing engines recover, restore the prior cascade explicitly —
   # do not leave the narrowed cascade in place indefinitely:
   gh variable set AGENT_REVIEW_REVIEWERS --body "<the recorded prior value>"   # or: gh variable delete AGENT_REVIEW_REVIEWERS
   gh variable set AGENT_REVIEW_PRIMARY --body "<the recorded prior value>"     # or: gh variable delete AGENT_REVIEW_PRIMARY
   ```
7. Empty-commit retriggers can prove the fix after the runner is repaired, but they do not repair the healthcheck, and they are not how to re-run a review. To re-run a review after fixing the cascade, rerun only the exact existing job: `gh run rerun --job <agent-review job id>` — never close/reopen the PR, never push an empty commit, and never dispatch a whole workflow to manufacture a replacement event. `.github/workflows/review-infra-rerun.yml` does exactly this by itself (hstack#5392): every 15 minutes it re-runs that job of an open PR whose newest verdict on its head is INFRASTRUCTURE, after the earliest `QUOTA-REFUSED … resets at <UTC>` time the verdict names, or `review.infra_rerun.backoff_minutes` after a verdict that names none, at most `review.infra_rerun.max_attempts` times per head, and records each attempt in a PR comment. A verdict that names a signed-out reviewer is not re-run on that backoff: it waits until a reviewer is seen answering on another PR, or until the login alert says that it is signed in again. A cause that waiting does not fix (an expired login, a size bound) still needs the steps above first.
8. If every reviewer engine is down and cannot be repaired immediately, post a `USER DECISION REQUIRED:` PR comment with the choices: wait for the exhausted engine's quota, run `claude setup-token`, or have the user merge through the documented override path.

## Codex weekly-headroom gate — a codex rung never spends extra credits

OPERATOR RULING 2026-10-05: Codex is used up to its weekly limit and never on extra credits. A hook checks the weekly limit before each use, and Codex runs only with more than 5 % of the weekly limit left.

A ChatGPT-plan Codex account past its weekly allowance does NOT refuse: `codex exec` keeps answering and draws on purchased credits (measured that day: `used_percent: 100` on the weekly window, `credits.has_credits: true`, reviews still served). The refusal-based quota detection can therefore never see it. So `agent-review.sh` asks first: before ANY codex invocation — the `--healthcheck` ping, the pre-stage probe and the review itself — `codex_weekly_headroom_gate` runs the sibling `codex_weekly_headroom.py` with the runner's `CODEX_HOME` (`$CODEX_HOME` or `~/.codex`). The helper makes one free, read-only `GET https://chatgpt.com/backend-api/wham/usage` with the token from `auth.json` (sent in a header from the process — never printed, never in argv; `auth.json` is written only by the token refresh below) and reads the WEEKLY window, identified by `limit_window_seconds == 604800`, never by position (it is `primary_window` on some plans and `secondary_window`, behind a 5-hour primary, on others). Headroom is `100 - used_percent`. A cascade run asks once per rung.

| Helper verdict | Exit | What the cascade does |
| --- | --- | --- |
| `USABLE` — headroom STRICTLY above the floor | 0 | invokes the rung as before |
| `EXHAUSTED_WEEKLY` — headroom at or below it (95 % used = 5 % left = NOT usable) | 10 | skips it like any quota-exhausted rung: `<rung>: QUOTA-REFUSED (authenticated; the account quota is spent): … resets at <UTC time> (used X%, headroom Y%, threshold Z%)` |
| `UNPROVABLE` — the reading could not be obtained | 11 | **FAILS CLOSED**: skips it as `<rung>: WEEKLY-HEADROOM-UNPROVABLE (skipped, fail closed; NOT proof the quota is spent): …`, naming the rung, the auth path and the cause — it is not proof the quota is spent, and it will not recover on its own |

In every refusing case `codex` is never executed for that rung, the cascade falls through to the next rung, and the verdict's fallback reason and reviewer diagnostics carry the line. A skipped rung is never fatal while another rung is healthy; when NO rung produces a verdict the review is an INFRASTRUCTURE verdict naming the rungs skipped at the gate. Knobs (runner environment; the workflows do not override them):

* `AGENT_REVIEW_CODEX_MIN_WEEKLY_HEADROOM_PERCENT` — the floor, default `5`, any number with `0 <= value < 100`. A non-numeric or out-of-range value is refused loudly (helper exit 2) and every codex rung is skipped as UNPROVABLE until it is fixed.
* `AGENT_REVIEW_CODEX_WEEKLY_HEADROOM_GATE` — `1` (default) enforces; `0` BYPASSES the gate and logs `codex weekly-headroom gate: BYPASSED …` on every codex rung. It exists because the gate fails closed on a private endpoint: if the payload changes shape, every codex rung is dropped until a code change lands, and this is the operator's way to restore them meanwhile. Any other value stops the script.

**An expired token refreshes itself (hstack#6072).** Before, an expired access token was a dead end: the gate skipped the rung before `codex` ran, and only a `codex` run refreshed the token, so it never refreshed. Now, on an HTTP 401 from the usage endpoint, the helper loads its sibling `codex_token_refresh.py` (staged from trusted main beside it, like the helper) and refreshes the token once the way the Codex CLI does: one `POST https://auth.openai.com/oauth/token`, form encoded, `grant_type=refresh_token` with the stored refresh token and the CLI's client id (read from codex-cli 0.170.0, `login/src/auth/manager.rs`). No model is called, so no credit is spent, and the operator ruling above is unchanged. It holds the CLI's own `auth.lock` (flock) while it reads, refreshes and writes, so two reviews or a running `codex` never spend the same refresh token twice, and it replaces `auth.json` atomically, mode 600, keeping its owner, with the new tokens and `last_refresh`. Then it reads the usage once more. No token, answer body or file content is ever printed. The outcomes:

* refreshed and readable: the usual verdict, as if the token had never expired;
* the token endpoint refused the refresh (HTTP 400/401/403: the refresh token is revoked, expired or reused), the file has no refresh token, or the usage still answers 401: `UNPROVABLE`, cause `http_401`, the detail ending `re-login needed: ssh -t root@<host> 'sudo -u <account> -H codex login --device-auth'` (the host and account the gate ran as). The credential-health issue (`Reviewer credential dead: <rung> (http_401)`) is filed as before, and check-platform's `reviewer_credentials` row FAILs on it with the box's address from `.hstack.yaml`;
* a transient failure (the token endpoint unreachable or answering 5xx, `auth.lock` held for 10 s): `UNPROVABLE`, cause `token_refresh_failed`; the next review tries again.

Diagnose one rung without printing its token (the exit code is the verdict): `python3 scripts/codex_weekly_headroom.py --codex-home ~/.codex --rung codex` (JSON: `verdict`, `used_percent`, `headroom_percent`, `threshold_percent`, `reset_at`, or `cause`/`detail`; add `--format summary` for the line the cascade prints).

UNPROVABLE causes, and what each needs:

* **the helper file is MISSING** — `codex_weekly_headroom.py` ships as a sibling of `agent-review.sh` (`hstack sync` renders it into `scripts/` and `.github/`, and the review workflows stage it from trusted `main` into the directory the reviewer runs from). A repository that carries the cascade without it skips every codex rung, naming the missing path. Fix: run `hstack sync` and merge the result.
* `http_401` — the access token in `auth.json` is expired or revoked. Access tokens last about ten days and only a real Codex run refreshes one; the gate does NOT refresh it and does not implement OAuth, and `codex login status` reads the file without validating it. **Consequence to know:** a rung held out for a whole week as EXHAUSTED can come back as `http_401` instead of USABLE, because nothing ran Codex under that home meanwhile. Fix: `CODEX_HOME=<home> codex login` on the runner host.
* `auth_missing` / `auth_unreadable` / `auth_malformed` / `auth_incomplete` — no usable ChatGPT login at `<home>/auth.json`.
* `api_key_billed` — the login is an API key (`OPENAI_API_KEY`, or an `auth_mode` other than `chatgpt`), which has no weekly plan window and meters every call. It is refused rather than guessed at.
* `no_weekly_window`, `payload_malformed`, `used_percent_not_numeric`, `http_<status>`, `timeout` (10 s), `network_error` — the endpoint did not give a trustworthy reading.

## Grok weekly reserve — part of Grok's week is kept free

Founders' decision, 2026-12-24: 30 % of Grok's weekly limit is kept free, so that Grok stays usable for other things. Before any grok invocation (the `--healthcheck` ping, the pre-stage probe, the review), `agent-review.sh` runs the sibling `grok_weekly_headroom.py` under the runner account's own Grok login. It reads the weekly percentage from `grok agent stdio` (`_x.ai/billing`): no model is called.

| Helper verdict | Exit | What the cascade does |
| --- | --- | --- |
| `USABLE`: MORE than the reserve is left | 0 | invokes the rung, and logs the reading |
| `EXHAUSTED_WEEKLY`: the reserve or less is left (70 % used = 30 % left = NOT usable) | 10 | skips it: `grok: QUOTA-REFUSED (authenticated; the rest of the Grok week is kept free): … resets at <UTC time> (used X%, headroom Y%, reserve Z%, read N min ago)` |
| `UNPROVABLE`: no reading, and no recent one kept | 11 | skips it as `grok: WEEKLY-HEADROOM-UNPROVABLE …` and goes on to the next rung. When NO other rung gave a verdict, grok gets one last-resort turn without a reading, so a silent meter never stops the reviews |

The verdict's fallback reason names the skip and its cause, after any earlier rung's. A reading takes 4 to 6 s (measured 2026-12-24) and is given 20 s. A good one is kept in `~/.cache/hstack/grok-weekly-headroom.json` (percentages and times only, no login): it is reused unasked for 10 minutes, and when the meter does not answer it decides for up to 6 hours, with its age in the line; at or under the reserve it decides until the week resets.

* `AGENT_REVIEW_GROK_MIN_WEEKLY_HEADROOM_PERCENT`: the reserve, default `30`, any number with `0 <= value < 100`. Another value is refused by the helper (exit 2), and grok is then asked only as the last resort.
* `AGENT_REVIEW_GROK_WEEKLY_HEADROOM_GATE`: `1` (default) enforces; `0` bypasses the check and says so on every grok rung.

Read it by hand on the runner, as the runner account: `python3 scripts/grok_weekly_headroom.py --format summary`. A login that is refused reads `UNPROVABLE` too: `grok login --device-code` as that account repairs it.

## Claude review approval gate: a Claude rung runs only on a founders' approval

Founders' decisions, 2026-12-16 (hstack#6573): every Claude rung (`claude`, `claude2`, `claude3`, `claude4`) runs last, and only on a slot of a founders' approval, worth `AGENT_REVIEW_CLAUDE_GRANT_REVIEWS` (20, a policy ceiling the environment may only lower) reviews. One fleet ledger counts them. In the cascade, after the cheaper skips and BEFORE the pre-stage probe (the probe already invokes the account), `claude_review_grant_gate` runs the sibling `claude_review_grants.py claim`. One review takes one slot, however many Claude rungs it tries. `--healthcheck` takes no slot. There is no variable that turns the gate off.

| Line in the verdict's diagnostics | What happened | What to do |
| --- | --- | --- |
| `<rung>: CLAUDE-REVIEW-APPROVAL-NEEDED (skipped; the rung was not invoked): no approval has reviews left; request <url>` | No approval has a slot left. The helper listed this review on the open request. When no other rung answered, the verdict is INFRASTRUCTURE and opens with "waiting for approval". No runner is held. | Nothing on the runner. Where the approval relay (`hstack review-grant relay`) is installed and running, the founders' `/approve-claude-reviews` comment on the request re-runs it; where the re-run janitor is, so does Codex or Grok answering again on another PR. Where neither runs, re-run the job by hand once a grant is available. An agent never approves. |
| `<rung>: CLAUDE-REVIEW-APPROVAL-UNPROVABLE (skipped, fail closed; the rung was not invoked): <cause> [<code>]` | The slot could not be proven. Every later Claude rung of the run is skipped the same way, without another ledger call. | Fix the cause the code names (below), then re-run the job. Codex and Grok are unaffected. |

UNPROVABLE causes, and what each needs:

* `helper_missing`: `claude_review_grants.py` (and its four `claude_review_grants_*.py` modules) is absent beside the script. Run `hstack sync`, and make sure the review workflow stages it from trusted `main`. A branch whose workflow predates that staging step skips its Claude rungs until it takes `main`.
* `review_unidentified`: the run lacks one of `GITHUB_REPOSITORY`, `GITHUB_RUN_ID`, `GITHUB_RUN_ATTEMPT`, `PR_NUMBER`, `REVIEW_SHA`, or the job's numeric id, which comes from the jobs API and needs `actions: read` on the review job.
* `no_token_file`, `token_file_unreadable`, `token_file_empty`: the ledger is another repository and the runner lacks a readable `~/.config/hstack/agent-review-grant-ledger-token` (or the file `AGENT_REVIEW_GRANT_LEDGER_TOKEN_FILE` names): mode 0600, the token alone. It is NEVER put in a `.env` or a workflow secret, because every reviewer CLI would inherit it. The script unsets `AGENT_REVIEW_GRANT_LEDGER_TOKEN` if it finds it in its environment, with a warning.
* `timeout`, `gh_failed`, `unparsable`, `page_limit`, an uncertain reservation, `helper_failed`: the ledger could not be read or written. An uncertain slot counts as spent. Re-run the job once GitHub answers.

After the cascade, the held slot is settled once: `verdict:<V>` when a Claude verdict is published (its header then reads `**Claude review approval:** grant #<n> slot <k> of <size>`), `no-verdict` when a Claude rung ran and gave none, `released:not-invoked` when every Claude probe failed (the slot goes back). A failed settle is a `::warning` and never changes the verdict.

## Reviewer keys: which account, installing one, reloading the runners

Three operator tools (hstack#4534). An agent never reads, prints or receives a token: it may only open the install window.

**Where the logins live.** On a Mac runner `scripts/load-runner-tokens.sh` looks for each login at every review job, in this order:

1. the secret store of the user the runner runs as: one file per login, named like the variable, in `~/.config/hstack/secrets` (or the absolute path in `HSTACK_SECRETS_DIR`), which `hstack secret run --files` checks and reads. Not the login Keychain: a runner's session cannot read it;
2. the `.env` file, as before.

The job's log names every login, never a value:

| Line | Meaning |
|---|---|
| `<KEY>: from this host's secret store` | nothing to do |
| `<KEY>: still lives in a file (<path>); this host's secret store did not give it` | it was loaded; move it when you can |
| `<KEY>: only the job's own environment has it …` | the runner's own `.env` or its service sets it; it was loaded as before |
| `<KEY>: this host's secret store may hold it and did not hand it over: <why>` | the `.env` file was read instead. Why: no hstack command (`HSTACK_CLI`, `~/.local/bin/hstack`, then `PATH`), one that cannot start (its Python is gone), a file another user can read, a value that is not one line, no answer in 60 s, or a host whose `hstack secret run` goes to a broker |
| the annotation "Reviewer login not loaded" | the store did not hand it over and no `.env` has it: that reviewer cannot run |
| `found nowhere, so a reviewer that signs in with one of them cannot run: <KEY>, …` | neither place has these; right for an account you do not use |

**Moving a Mac runner host's logins into the store**, once per host, by a person, as the user the runners run as:

1. `~/.local/bin/hstack secret run --help` prints a usage line with `--files`. Otherwise install or update the hstack command first.
2. `install -d -m 700 ~/.config/hstack/secrets`. Keep that folder out of whatever is synced or shared.
3. Run the installer below for each login and paste the token (the one in use, or a new one from `claude setup-token`). With the folder there, it puts the login into the store and says so.
4. Start a review and read its log: every login you moved says `from this host's secret store`.
5. Take the `CLAUDE_CODE_OAUTH_TOKEN…` lines out of the `.env` files once nothing else reads them: every project whose runners are on this host must have synced a loader that asks the store, and `scripts/claude-own-pr-daemon.sh`, where it runs, still reads `CLAUDE_CODE_OAUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN_FALLBACK` from its `.env`.
6. `hstack secret copies` lists the dated copies of the runners' `.env` files, which still hold the old logins. Read the list, then `hstack secret copies --remove`.

**A Linux runner is unchanged.** Its listener hands every job the file it read when it started, and the workflow does not run the loader there: its logins stay in that file.

**Which account is behind each key.** `python3 scripts/reviewer_key_accounts.py --env-file <path/to/.env>` probes every variable of `_TOKEN_KEYS` in `scripts/load-runner-tokens.sh` (`CLAUDE_CODE_OAUTH_TOKEN` through `_FALLBACK4`). A `claude setup-token` token cannot read `/api/oauth/profile` (HTTP 403), so for each key present it sends ONE `POST /v1/messages` with `max_tokens: 1`, `anthropic-beta: oauth-2025-04-20` and the Claude Code system line. It prints one row per variable: the HTTP status, `anthropic-ratelimit-unified-7d-utilization`, `anthropic-ratelimit-unified-7d-reset` in Europe/Paris, and `anthropic-organization-id`. A key missing from the file reads `absent`. Nothing else is printed: no token, no other header, no body. To name the account of each key, open each account's claude.ai usage page (Settings → Usage) and match its weekly reset time and percentage to a row. Each account has its own reset instant, so the reset time is the match, and the utilization confirms it. An account that answers 429 still sends the headers. `--model` overrides the probe model (default `claude-haiku-5-5`).

**Installing a new key.** `scripts/install-reviewer-token.sh` is run by the operator in a terminal. An agent runs only `bash scripts/open-reviewer-token-install.sh [same arguments]`, which opens that terminal (macOS `osascript`) and refuses any argument that looks like a token. The installer prompts with `read -rs` and refuses anything that is not `sk-ant-oat01-…` of at least 60 characters. Then it updates every target, and one line per target says where the login went:
- the **secret store** of the target's host, when that is a Mac with the store's folder and an hstack command, and the target file is the user's own or absent. The new login is written beside the old one, read back through `hstack secret run`, then renamed over it. The `.env` is not touched. If the login cannot be read back, the `.env` is written as below, unless the store holds an older login of that name: then the target fails and nothing changes, because the store is asked first;
- otherwise a **local** `.env` keeps its inode, owner and mode, and a failure can never lose its other lines (hstack#4547):
  - under a `mkdir` lock beside the file, it is first copied to a sibling backup;
  - the new content is built from that copy in a sibling temp file, `sync`ed, and verified (exactly one key line, every other line unchanged);
  - a change by another writer since the copy aborts the install;
  - only then is the temp copied over the target with one `cat >` and compared. A failed or interrupted copy is restored from the backup, and a failed restore keeps the backup and names it;
- or a **remote** `host:path`, reached over ssh with `StrictHostKeyChecking=yes`: an unknown host is a failed target and is never trusted on first use. There the new line goes into a temp file, which takes the target's mode and owner and is renamed over it.

It prints `updated N of M targets` and one `FAILED: <target> (<cause>)` line per failure. The cause is one of: `missing`, `not a regular file`, `not writable`, a `verify mismatch` with the key-line count read back, a store that keeps an older login, or an ssh / remote-write exit status. `--check` runs `claude -p` once with the new token in its environment. It prints PASS, or `FAIL (exit <n>)` with a fixed class when the answer shows one (`authentication refused`, `usage or rate limit`, `network`); it never prints the answer itself, which could echo the token. Once it has prompted, it clears the clipboard on every exit, a refused paste included. The token moves through `read`, `printf`, a pipe and an environment variable, never an argv, a log or a history file. The key and the targets come from `--key` / `--target` (repeatable) / `--known-hosts`, or else from `.hstack.yaml`, read when the installer runs:

```yaml
review:
  token_install:
    key: CLAUDE_CODE_OAUTH_TOKEN_FALLBACK4
    targets:
      - ~/path/to/repo/.env
      - other-host:~/path/to/repo/.env
    known_hosts: ~/.ssh/known_hosts   # optional
```

**Reloading the runners.** A **Mac** runner needs nothing more: `scripts/load-runner-tokens.sh` reads the store and `.env` at every job. A **Linux** runner reads `.env` only when its listener starts, so after an install run `scripts/restart-linux-review-runner.sh --known-hosts <pinned file> <host> <instance>` (`linux-runners` group) for each one. It saves the runner's custom labels from the GitHub API (to `--state-dir`, default `$TMPDIR`), waits until the API reports the runner idle, and runs `scripts/drain-linux-ci-runner.sh … stop` and then `… start`. Then it restores the saved labels with one `PUT …/labels` and reads them back. If any step fails, it prints the command that restores the labels by hand.

## Why this doc exists

The failure mode surfaced 2026-05-04 on hstack PRs #492, #493, and #494: three PRs went red at once because the shared runner host's reviewer CLIs were unhealthy, and workflow reruns kept re-hitting the same broken host state. The fix is always on the runner host, never in the PR.
