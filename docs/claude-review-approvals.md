# Claude review approvals

Every Claude reviewer rung of Agent PR Review (`claude`, `claude2`, `claude3`, `claude4`) is the last resort and runs only on a slot of a founders' approval. One approval is worth 20 reviews. The `claude-api` rung, billed to an Anthropic API key, runs after all of them under a daily cap instead (see "The claude-api rung"). This page covers how an approval is given, what a waiting review looks like, how to read the board, and how to switch a rung off at once.

## The rule and why

Founders' decisions, 2026-12-16 (hstack#6573):

- All Claude rungs run last, after every other reviewer, whatever order `AGENT_REVIEW_REVIEWERS` lists.
- A Claude rung is invoked only with a founders' approval, 20 reviews per approval (`AGENT_REVIEW_CLAUDE_GRANT_REVIEWS`, a ceiling the environment may lower and never raise). The 21st review needs a new approval, even when reviews race.
- One fleet ledger counts every repository's reviews against the approvals.
- With no approval left, the review waits and asks once; it never falls back to a Claude rung without one.
- A ledger that cannot be read fails closed: the rung is skipped. No variable turns the gate off.

The Claude accounts are shared by every repository, so a review loop on a busy day could spend a week of an account in hours. The approval makes each batch of 20 a decision of the founders.

## What a review does at a Claude rung

The cascade asks the helper `claude_review_grants.py claim` for this run's slot before the rung's probe (the probe already invokes the account). One review takes one slot, however many Claude rungs it tries. the review script's health check takes no slot. After the cascade the slot is settled once: with the verdict, with no verdict, or released when every Claude probe failed.

A skipped rung leaves one of two markers in the verdict's diagnostics. The rung was never invoked in either case.

| Marker | Meaning | What to do |
| --- | --- | --- |
| `CLAUDE-REVIEW-APPROVAL-NEEDED (skipped; the rung was not invoked)` | No approval has reviews left. The review is listed on the open request. When no other reviewer answered, the verdict is INFRASTRUCTURE and opens with "waiting for approval". No runner is held. | Nothing on the runner. The founders approve (next section), and the review is re-run once. Codex or Grok answering again on another PR also re-runs it. |
| `CLAUDE-REVIEW-APPROVAL-UNPROVABLE (skipped, fail closed; the rung was not invoked)` | The slot could not be proven. The line ends with a cause code in brackets. | Fix the cause (token file, helper missing, run not identified; the codes are in `docs/reviewer-healthcheck-triage.md`, "Claude review approval gate"), then re-run the job. |

A Claude verdict that ran carries `**Claude review approval:** grant #<n> slot <k> of <size>` in its header.

## How the founders approve

1. **They are told once.** When reviews wait, the relay (`hstack review-grant relay`) posts ONE room message per request to the member set in `review.claude_grants.member`, at most once per `review.claude_grants.ask_interval_hours`. The message is only a notice.
2. **They approve on GitHub.** The approval is a comment on the open request issue (label `claude-review-grant-request`) in the ledger repository, whose first non-empty line is exactly:

   ```
   /approve-claude-reviews
   ```

   It counts only from the ledger repository's owner account (`author_association` OWNER). A comment by anyone else, or on another issue, is not an approval.
3. **The relay acts.** It opens a grant issue for the approval (20 slots), verifies each waiting review on GitHub, and re-runs each exactly once. It is crash-safe from the ledger alone.

**Agents never approve.** There is no command that approves: `hstack review-grant` has `relay`, `status` and `service` only. An agent that sees a waiting review reports it and moves on. Every approval appears on the board with its author and time.

## Seeing what is left

```
hstack review-grant status          # grants, slots left, last approval, open request, unfinished reconciliations
hstack review-grant status --json
```

Both are read-only. `--config <.hstack.yaml>` picks the repository's config when you are not under it.

The board section `claude_reviews` (`scripts/check-platform --section claude_reviews`) grades the same ledger:

| Row | Reads |
| --- | --- |
| `claude_reviews_rung_daily/<rung>` | Counted Claude reviews of that rung in the last 24 h over the whole ledger, with the three repositories that used most. WARN above 20. |
| `claude_review_grants` | Open grants, slots left, the last approval (link, author, time in Paris). FAIL when slots or claims exceed the approval's size, or an approval fails the test above. |
| `claude_review_request` | WARN while an unapproved request is open: its age, how many reviews wait and where, and the action "comment `/approve-claude-reviews` on <request url>". WARN when the relay seems down after an approval. |
| `claude_review_unclaimed` | FAIL when a Claude verdict has no claim in the ledger: a Claude review ran outside the gate. |

The fleet row `fleet_claude_gate/<repository>` (section `fleet_claude_gate`) grades each repository's readiness for gated Claude reviews, apart from whether its rotation lists a Claude rung. A Claude rung in rotation on a repository that is not ready is a FAIL.

## Switching a rung off, and back on

**Off, at once:** set the repository variable `AGENT_REVIEW_DISABLED_REVIEWERS` to the rung names, space or comma separated (for example `claude2`). The rung stays configured with its credentials, and is never probed nor invoked. An unknown name, or a rotation left empty, refuses the run.

**On again:** a variable can disable a rung, never re-enable one. The disabled set is the union of the variable and `AGENT_REVIEW_DISABLED_REVIEWERS` in `.github/agent-review-policy.sh`. To put one rung back, remove only that name from both: edit the variable so the other names stay (`claude2,claude3` becomes `claude3`; unset it only when it holds that rung alone), and change the policy file in hstack (a PR, a release, then `hstack sync` in each repository).

## One plan account per review, and no bursts

Founders' decisions, 2026-12-18 (hstack#6573): one plan account, then the API key; and a hard cap on the plan login, to prevent bursts.

- **One plan account per review.** A review uses at most one plan Claude rung (`claude`, `claude2`, `claude3`, `claude4` or `claude-fallback`). When it fails, times out or is exhausted, the cascade goes straight to `claude-api`; every later plan rung is skipped with `<rung>: skipped: one plan Claude account per review`.
- **At most one plan-login review in flight per repository**, across every runner. The lock is the repository label `hstack-claude-plan-lock`: creating a label is atomic, so the run that creates it holds it, and deletes it after the cascade. A lock older than the review's whole budget (the longer of `AGENT_REVIEW_TOTAL_TIMEOUT_SECONDS` and the reviewer timeout) plus 10 minutes is a crashed run's and is taken over. Taking over and releasing both run under a second label, `hstack-claude-plan-lock-mutation`, and re-read the lock there; every delete names the label's node id as read, so two runs never both take over one expired lock (or guard), and a run never deletes a lock or guard a successor re-created. A failed label call quotes GitHub's own cause; only `already_exists` reads as another review's lock.
- **A minimum gap between two plan-login reviews**: `review.claude_plan.min_gap_minutes` in the base `.hstack.yaml` (default 10, 1 to 1440, rendered as `AGENT_REVIEW_CLAUDE_PLAN_MIN_GAP_MINUTES`). The last start is the description of the label `hstack-claude-plan-last`, read and written under the lock.
- A review that would break either rule skips the plan rung (`<rung>: skipped by the plan anti-burst cap: ...`): `claude-api` answers, or, with no key or past its cap, the review ends without a verdict and is re-run later. It never bursts. An unreadable label fails closed.

## The claude-api rung (an API key, last of all)

Founders' decision, 2026-12-18 (hstack#6573): headless Claude on a plan login stays for agent reviews under the approval cap above, and more plan usage needs the founders' approval. An Anthropic Console API key is the fallback. The rung `claude-api` is that fallback:

- **The same Claude review, billed to the key only.** It runs the claude CLI with `ANTHROPIC_API_KEY` from the repository's Actions secret of that name, every plan token unset and an empty temporary `CLAUDE_CONFIG_DIR`, so no plan login can be picked up. The review script takes the key out of the environment as soon as it starts and gives it to this rung alone: codex, grok and the plan Claude rungs never see it. The key is never printed and never reaches a file: inside the rung, `claude` is a shim that replaces the key in the CLI's stdout and stderr before they are written anywhere (the output, its `.raw` copy, the stderr sidecar, every packed call), and the stage's files are scrubbed again afterwards. A body re-judge hands the key to the script's own restart alone.
- **Always last.** It runs after codex, grok and every plan Claude rung, whatever order `AGENT_REVIEW_REVIEWERS` lists, and an `AGENT_REVIEW_PRIMARY=claude-api` falls back to the rotation's head. The cascade stops at the first verdict, so the key is billed only when no earlier rung produced one.
- **No approval slot.** It needs no founders' approval per batch and takes no slot of the ledger; the board's `claude_review_unclaimed` row does not count its verdicts.
- **A daily cap per repository.** `review.claude_api.daily_reviews` in the base `.hstack.yaml` (default 20, a positive integer of at most 4 digits; a malformed value fails `hstack sync`, naming the file) is rendered into the review job as `AGENT_REVIEW_CLAUDE_API_DAILY_REVIEWS`. The day's count is the number of Agent Review verdict comments the review workflow itself posted (its bot logins, the `## Agent Review — ` heading) since 00:00 UTC in the repository whose `**Used reviewer:**` line names `claude-api`; anybody else's comment never counts. The count is read under the repository label lock `hstack-claude-api-lock`, held from the count until the verdict is posted, so two concurrent reviews never both take the last review of the day. At the cap the rung is skipped; more needs the founders' approval (raise the knob by a PR).

A skipped claude-api rung leaves one line in the verdict's diagnostics, and claude was never invoked:

| Line | Meaning | What to do |
| --- | --- | --- |
| `claude-api: no ANTHROPIC_API_KEY secret, skipped` | The secret is not set in this repository. | Nothing, unless the founders want the rung here: add the secret (below). |
| `claude-api: daily cap reached (<n> of <cap> ...)` | The repository used its claude-api reviews for the UTC day. | Wait for 00:00 UTC, or the founders raise `review.claude_api.daily_reviews`. |
| `claude-api: another claude-api review is in flight ...` | Another review holds `hstack-claude-api-lock` until its verdict is posted. | Re-run the job after it; a crashed run's lock expires after the review's whole budget plus 10 min. |
| `claude-api: the admission lock could not be taken: ...` | The label API failed; GitHub's cause is quoted (fail closed). | Re-run the job once GitHub answers. |
| `claude-api: today's claude-api reviews ... could not be counted ...` | The comments API read failed (fail closed). | Re-run the job once GitHub answers. |
| `claude-api: AGENT_REVIEW_CLAUDE_API_DAILY_REVIEWS='<v>' is not a positive integer ...` | The rendered cap was hand-edited (fail closed). | Run `hstack sync`. |
| `claude-api: the helper ... is MISSING ...` | `agent-review-claude-api.sh` is not beside the review script on main. | Run `hstack sync`. |

**Turning it on in a repository** needs a review script and a CI workflow that support this rung. hstack's own do; a repository that keeps its own review script (last section) adds the rung to it first, because a script that does not know the name `claude-api` can refuse the whole reviewer list. Then it is the founders' two actions: add the key as the Actions secret `ANTHROPIC_API_KEY` (`gh secret set ANTHROPIC_API_KEY --repo <owner>/<repo>`, typed by them), then append the rung to the variable: `AGENT_REVIEW_REVIEWERS=codex,grok,claude-api`. **Off, at once:** `AGENT_REVIEW_DISABLED_REVIEWERS=claude-api`, or delete the secret.

## The ledger

One fleet ledger: the issues of one repository (the hstack repository), named by `review.claude_grants.ledger_repo` in `.hstack.yaml`. Per-repository ledgers are not supported.

| Object | What it looks like |
| --- | --- |
| Request | An issue labelled `claude-review-grant-request`, listing the reviews that wait. At most one is open and unapproved. |
| Approval | A comment on a request, first line `/approve-claude-reviews`, by the owner account. Its comment id is the approval's identity. |
| Grant issue | An issue labelled `claude-review-grant`; its first body line names the approval. Copies share the approval's slots and never add a review. |
| Slot label | `crg-<approval>-<k>`, k from 1 to 20. Creating the label reserves the slot; GitHub refuses a second creator. **The label is the reservation.** |
| Claim | A comment on the grant issue recording which repository, PR, head, run and rungs used the slot. **A claim is only the audit.** |

Editing or deleting a label, a claim or an approval by hand shows in the issue's timeline and as a FAIL on the board. Do not.

## The ledger token

A review of a repository other than the ledger repository reads the ledger with its own token:

- Name: `AGENT_REVIEW_GRANT_LEDGER_TOKEN`, a fine-grained token with Issues read and write on the ledger repository only.
- Place: the file `$HOME/.config/hstack/agent-review-grant-ledger-token` of the user that runs the reviews (`AGENT_REVIEW_GRANT_LEDGER_TOKEN_FILE` names another path), mode 0600, holding the token alone. Put it on every review host.
- **Never** in a `.env` or a workflow secret: every reviewer CLI would inherit it. The review script unsets `AGENT_REVIEW_GRANT_LEDGER_TOKEN` when it finds it in its environment, with a warning. Only the helper reads the file and hands the token to its own `gh` child.
- When the ledger is the job's own repository and the file is absent, the job's own `GH_TOKEN` is used.

Check a host, as the review user (it creates a probe label, requires GitHub to refuse a duplicate, deletes it):

```
python3 scripts/claude_review_grants.py probe --ledger-repo <owner/name> --repo <owner/name>
```

`--repo` is the repository the host reviews. A PASS line means the token reads and writes the ledger and slot reservation is atomic. A missing file reads `no_token_file`.

## A repository with its own review script

A repository that excludes the review script from sync (`sync_exclude`) gets only the helper files (`scripts/claude_review_grants*.py`), the adoption check, the `hstack review-grant` command and this page. Its own review script, policy, CI workflow and board are its own, so in its own PRs it must:

1. Call the helper's `claim` before any Claude rung (`claude` to `claude5`) with the same exit codes (0 held, 10 approval needed, 11 unprovable, both skipped), and `settle` after. The helper takes any rung name, so a fifth rung needs no canonical change.
2. Keep every Claude rung after every other reviewer, and read the disabled set (`AGENT_REVIEW_DISABLED_REVIEWERS`, variable plus policy file).
3. Set `review.claude_grants.ledger_repo` in its `.hstack.yaml` to the fleet ledger, and have every review host hold the ledger token file (previous section).
4. Port the `claude_reviews` board rows into its own board, or rely on the hstack fleet row.
5. Prove adoption while its Claude rungs stay out of rotation. In its CI, on every push to its default branch, run the check against its own review script:

   ```
   bash scripts/claude_review_gate_adoption_check.sh \
     --publish-repo <owner/name> --publish-sha <head sha> \
     --publish-script <path of the executed review script> \
     --ledger <fleet ledger owner/name> <review script>
   ```

   The check runs the script with stub codex and grok CLIs that fail, a stub helper answering 10 and then 11, a trap on `claude` and a scrubbed environment. It passes only when the trap recorded no call, both Claude rungs carry the two markers above, and the verdict is INFRASTRUCTURE. The check itself needs no reviewer credential and spends no review. Publishing the result with `--publish-repo` needs a GitHub token with `statuses: write` on the repository (in CI, the job's own `GITHUB_TOKEN` with that permission); never the ledger token. It sets the commit status `claude-review-gate-adoption` (`pass script=<blob> ledger=<ledger>`), bound to the review script's blob: a changed script makes the status stale and the check must run again.

   `fleet_claude_gate/<repository>` reads ready only from a current status. Until it does, the repository's `AGENT_REVIEW_REVIEWERS` stays without Claude rungs, and the row FAILs if one is listed.
