# Git Workflow

Procedural detail for git/GitHub operations in this repo. The load-bearing rules (never push to `main`, the agent-review merge gate, the no-auto-revert rule) also live in `CLAUDE.md`; this doc is the full procedure. The post-merge steps live in `docs/post-merge-sequence.md`.

## Identity (do not change)

- **Pin the `gh` token for `hadrien-de-march` — never run `gh auth switch`.** `~/.config/gh/hosts.yml` is SHARED by every project on the machine and can hold several logged-in accounts. Any peer session's `gh auth switch` (or `gh auth login`, which also makes the new account active) flips the ACTIVE account under every other session, and switching back holds only minutes before the peer flips it again — the peer has an equally legitimate claim on that file. The flip is a standing condition to be immune to, not a one-shot event to repair. Pin the token at the start of every shell that calls `gh` or pushes (shell state does not persist between an agent's bash calls):

  ```bash
  GH_TOKEN="$(gh auth token --user hadrien-de-march)" && [ -n "$GH_TOKEN" ] && export GH_TOKEN \
    || { echo "ERROR: no gh token for hadrien-de-march — log that account in with 'gh auth login'" >&2; exit 1; }
  ```

  The `&&` chain is the point, not decoration: `export VAR="$(cmd)"` always returns 0 because `export` reports on ITSELF, so a failed lookup would leave `GH_TOKEN` empty and `gh` would silently fall back to the ambient (possibly flipped) account — the exact failure the pin exists to prevent, while you believe you are pinned. `gh auth token --user <login>` returns THAT account's token whichever account is active.
- **The symptom does not look like auth.** A flipped account makes every bare `gh` call on this private repo fail with `Could not resolve to a Repository with the name 'hadrien-de-march/lose-it'`, which reads as a deleted repo, a typo, or a permission change. Run `gh auth status` before believing any "not found" on a repo you know exists.
- **The canonical scripts already pin.** Entry points that shell out to `gh` call `pin_gh_token()` (`scripts/codex_own_pr/_gh_account.py`): it resolves the account from `$HSTACK_GH_ACCOUNT`, else the `origin` remote owner mapped through `scripts/_daemon_gh_user_map.json`, leaves a preset `GH_TOKEN`/`GITHUB_TOKEN` untouched, and refuses loudly rather than falling back to the ambient account. The own-PR daemons go further and run with a private `GH_CONFIG_DIR` (`scripts/setup-daemon-gh-config.sh`). A session that genuinely needs a different account scopes it the same way — `GH_CONFIG_DIR=<private copy>` — and never mutates the shared file.
- `git config user.name "hadrien-de-march"` and the matching noreply email.
- Consumers that declare an `identity:` block in `.hstack.yaml` use that committer name/email instead — `hstack sync` re-applies it to the repo's git config.

## PR creation

- Work in a dedicated worktree, never in the shared checkout: the Dropbox-synced `$LOSEIT_REPO` must ALWAYS stay on `main` — a branch switch there corrupts every other agent's working copy via sync. Never branch, commit, push, or create a PR from `$LOSEIT_REPO`.
- Create the PR from the claimed worktree: pin the token and set the git identity above, then `gh pr create`.
- GitHub repo: `https://github.com/hadrien-de-march/lose-it`
- PRs are ready-for-review by default. Do not open draft PRs unless the user explicitly asks. If a PR was opened as draft by mistake, convert to ready immediately. "Not ready to merge yet" intent → open ready-for-review and add the `do-not-merge` label, never draft.
- **NEVER push directly to `main`** — feature branch + PR + CI only.
- **Author-side stale-tree check before every push**: `git fetch origin main && git diff origin/main...HEAD --stat`, and assert the file list is exactly the intended set — nothing wider (a stale base) and nothing narrower (a dropped file). Use the triple-dot form: two-dot compares trees directly and, once `main` advances, includes `main`'s own unrelated changes, so a healthy `BEHIND` branch could never read clean.

## Merge gate (full text)

- When required checks have actually run, completed successfully, every review comment and requested change is answered, and there are no merge conflicts, merge the PR without asking — via `bash scripts/guarded-gh-pr-merge.sh <pr>`, never a bare `gh` merge command.
- Do not merge while checks are still queued, pending, missing, or have not started yet. A queued run is not a passing run.
- **Both the CI aggregate AND the agent-review verdict must pass on the exact current head** before merging. `mergeable=MERGEABLE` only means "no conflicts" — it is NOT permission to merge (and see "`mergeable` is about a (head, base) PAIR" below: it may not even be about the current trees).
- Any push voids prior verdicts: after a rebase or fix push, re-confirm CI and review from scratch on the new head.
- A `BEHIND` branch may merge and must not be rebased merely because `main` advanced — merge `main` in only on a real conflict, or when `main` has fixed something the branch still contains (see below).
- **No merge-racing the review**: do not push a commit and immediately merge before the agent review has a chance to run. If CI is green but the review hasn't posted yet, the workflow is still in progress. Wait.
- **Address findings by severity**:
  - Any HIGH (or `DESIGN_CONFLICT`) is an absolute merge block — fix every HIGH in the parent PR (a `DESIGN_CONFLICT` is escalated, never patched).
  - **A head with a HIGH fixes its MEDIUMs in the same push.** Any HIGH (PASS or FAIL) means fix every HIGH and every MEDIUM in the parent before merge, in ONE batched push; a PASS that carries a HIGH is not merge-ready. The HIGH fix restarts review anyway, so deferring that head's MEDIUMs only costs a tracker, a cross-link and a follow-up PR for findings the parent could have fixed in the push it had to make. `review.fix_mediums_with_high` (default `true`, read from the BASE branch's `.hstack.yaml` like `review.medium_blocks_merge`) governs it: `own_pr_review_state.py` lists the MEDIUMs as `mediums_to_fix` inside `high_findings` and sets `deferral_route: false`. `false` restores the previous reading (fix the HIGHs, let the next verdict route the MEDIUMs). A MEDIUM-only verdict is unchanged: the deferral flow below applies.
  - **MEDIUM is a hard merge block by default.** `review.medium_blocks_merge` defaults to `true` (hstack#1331/#1381): the Agent Review verdict FAILs on a MEDIUM and `scripts/guarded-gh-pr-merge.sh` refuses the merge — reading the knob from the BASE branch's `.hstack.yaml`, so a PR cannot lower its own gate — UNLESS a validated medium-only deferral discharges it: an OPEN `deferred-medium` tracking issue plus a top-level `MEDIUMs deferred to issue #<N>` cross-link whose `**Source SHA:**` names the CURRENT head.
  - **Theme trackers (opt-in).** `review.medium_trackers.mode` (BASE branch, default `per_parent`: one tracker per parent) may be set to `theme`: deferred MEDIUMs then batch into one open `Deferred MEDIUM findings, theme <theme>` tracker per theme (the `themes:` path-glob map, `default_theme` otherwise). Each parent is its own section COMMENT (`## Parent #<pr>`, `owner:`, `**Source SHA:**`, the MEDIUM lines verbatim), posted by `codex_own_pr.deferral_theme_tracker` (the daemons and `deferral_restamp.py` call it), never by hand, and the gate reads the parent's OWN section. Sections and seals count only from authors with write, maintain or admin permission on the repository (the Actions bot counts as write), and only before the first seal. A pickup seals the tracker (`**Sealed by:** #<follow-up>`), so the next deferral of the theme opens a new one. A follow-up names the sections it fixes on a `Sections: #<parent>, ...` line; the tracker opens on the theme's first deferral, closes once when the follow-up that names it with `Fixes #N` merges, whatever sections are left, and is never reopened: the next deferral files a new one (OPERATOR RULING 2026-12-01, hstack#5572). The MEDIUM-Deferral Workflow of the own-PR command has the full rule.
  - `python3 scripts/own_pr_review_state.py <pr> --json` names the route mechanically. `medium_only_defer`: defer and merge the parent — a REPEAT round re-stamps the tracker the first round opened instead of filing a second one. `medium_only_fix_in_parent` (from the third deferral round on one parent): fix every MEDIUM in the parent in ONE batched push. The full procedure is `.claude/commands/own-pr.md` "MEDIUM-Deferral Workflow".
  - **A deferred-MEDIUM parent is READY: merge it in the same session that builds the deferral artifacts.** Once `own_pr_review_state.py` reports `medium_only_defer` and both artifacts (the tracker and the parent cross-link) name the current head, the deferral has already decided those MEDIUMs are not merge-blocking; holding the parent adds no safety and costs the deferral, because `main` advances and any later push voids the verdict. Leaving one open is a defect, not a safe pause. Sweep, don't wait to be asked: when wrapping up PR work, merge every eligible `medium_only_defer` and `clean_pass` head oldest-first. What still blocks is unchanged: a HIGH, a `DESIGN_CONFLICT`, a conflicted head, a gate check that is present and red.
  - MEDIUM is advisory ONLY where the base branch explicitly sets `review.medium_blocks_merge: false`. LOW is advisory under either policy and opens no deferral.
  - **A mandatory push does NOT license folding a deferred MEDIUM's fix into it.** When a `medium_only_defer` head also has a red CI check, a push is required — push ONLY what makes CI green, and still build the deferral artifacts for the MEDIUMs against the new head. The deferral exists to stop the parent entering another REVIEW round, not to avoid a push: a MEDIUM fixed in the parent re-triggers review on the new head, which returns new findings in the code just touched (measured at six rounds on one PR). The one exception is a MEDIUM that IS the red-CI cause — say so in the thread.
- **Disagree with a finding? Escalate, don't bypass.** Do not merge anyway. STOP and escalate the tradeoff with concrete evidence via a top-level `USER DECISION REQUIRED:` PR comment. Unilateral bypasses are forbidden.
- **User override mechanism**: when the user explicitly approves merging past a failed agent-review, the USER merges via the GitHub UI. The agent must NOT use `gh pr merge --admin` or any other bypass. The agent's role is to (1) escalate the finding with evidence, (2) document the user's approval in the PR thread, (3) confirm CI has passed.
- **The operator's own GitHub-UI merge on an Agent Review PASS is legitimate and routine** (operator ruling 2026-08-13, measured on a fleet repository: a green Agent Review is enough for that merge, because `main` catches a failing test and its fix is cheap in general). It looks identical to a gate violation: merges attribute to the operator's account whether they came from the UI or from automation, and a short gap between the verdict and the merge fits both a watching operator and a poller. So **do not assert and do not accuse**: state the timing evidence (verdict time, merge time, which checks had reported), name both possibilities, and ask; and do not quietly assume the operator did it and skip the question. The boundary is the actor, not the evidence: an operator merging by hand accepts the risk one PR at a time; automation merging on a review PASS alone is a defect worth raising (outside a configured focus or fast-platform rule), and an agent never merges that way itself. The residual risk is real: a reviewer does not run the suite, so when you merge behind a UI merge, the follow-up (main-red sweep, a fix) is still owed.
- **Architectural fix beats A/B/C escalation**: when the escalation lists a refactor option that is a code-level fix, do the refactor instead of asking.

### A review verdict is not a statement about the base

The agent reviewer judges the diff it is handed — it has no independent notion of what current `main` contains, so a stale-based head reads exactly like an intentional revert. Git records a TREE, not an intent: a head whose parent is current `main` but whose tree was built from an older base shows every path merged to `main` in between as a deletion. Measured in a fleet repo (2026-09-01): a one-commit head reverted seven paths from three freshly-merged PRs, including a guard protecting production monitoring. The reviewer caught it only because those deletions were visibly unrelated to the PR's purpose; a smaller stale set could plausibly have come back clean, and nothing in "review PASS + CI green + no lease" detects this class.

**The check reads the diff, never `git merge-base`.** Merge-base measures ancestry ("how far behind"); this incident is about content ("does this diff delete work that is on `main` right now"). When the stale-tree commit's parent IS current `main`, the merge-base equals `main`, every ancestry-scoped range is empty, and the deletions sail through. Before every merge, in addition to the gate above:

1. **Declared-paths subset**: `git diff --name-only origin/main...<head>` must be a subset of the paths the PR body declares. A touched path the body never names is unexplained scope.
2. **No undisclosed whole-file deletions**: `git diff --diff-filter=D --name-only origin/main...<head>` must be EMPTY unless the body names each deleted path and why.
3. **Every removed line is accounted for by the stated change — in declared and undeclared files alike.** Capture the diff first, then filter the CHECKED variable:

   ```bash
   d="$(git diff origin/main...<head>)" || { echo "REFUSING A VERDICT: git diff origin/main...<head> FAILED" >&2; exit 1; }
   printf '%s\n' "$d" | awk '/^-/ && !/^---/'
   ```

   The question is never "is this file on the declared list", it is "does the stated change explain this exact deletion". Declaring a file lowers the burden of proof; it never discharges it — a stale tree can add its intended line to a declared file while deleting a newer main-side safeguard in the same file.

An unexplained result from any of the three is a stale tree: a blocker, not a finding to argue with. **Repair**: do NOT `git merge origin/main` — a conflict-free merge resolves toward the stale side and silently reproduces the reverts. Re-cut the branch from current `origin/main`, replay only the intended commits/paths, prove each path that showed as deleted is byte-identical to `origin/main` (`git diff origin/main -- <path>` empty), then `--force-with-lease` the FEATURE branch.

### Behind-ness is benign — except when `main` has already fixed something the branch still contains

The rule above governs a stale TREE; this one governs a branch that is merely BEHIND, and the two need opposite repairs. Behind-ness is normally harmless — which is precisely why the one harmful case never gets examined. Measured in a fleet repo (2026-09-01): a textbook-healthy behind branch — `git merge-tree` clean, no whole-file deletions, ZERO overlap between the files it touches and the files `main` changed since the merge-base — still carried a module-level import that `main` had just fixed, so a repo-wide architecture test failed on its head. **File overlap is NOT the test**: a repo-wide guard reads a file the branch merely CONTAINS, never one it TOUCHES. And CI may not catch it either: a lane that was SKIPPED (a focus window, a path filter) is never RED, so the tests-green gate has nothing to refuse, and the reviewer judges the innocent diff.

**The check, for any branch more than a couple of commits behind**: ask "has `main` fixed anything this branch still contains?", not "does it conflict?" — `git merge-tree` answers only the second. Read the behind count (`git rev-list --count <head>..origin/main`) and, for a non-trivial count, run the repo-wide architecture/guard suites against the BRANCH tree rather than trusting a skipped lane. **Here `git merge origin/main` IS the correct repair** — the opposite of the stale-tree rule — so establish which case you are in first.

**The discriminator is deletions of MAIN'S lines**, and "of main's" is the entire content: every ordinary edit deletes a line (a replacement is a `-` plus a `+`), so an unscoped deletion count calls every real PR a stale tree. Scope the read to the files `main` also changed — a revert of main-side work must touch one. Run the fences as ONE script (they share `$MB` and `$OVERLAP`, and every refusal `exit`s instead of emitting a verdict): **a failed `git` read must never render as an empty overlap**, because empty means "merely behind, merge is the repair" — the FORBIDDEN repair for a stale tree.

```bash
set -euo pipefail   # a failed producer must not be masked by its filter's status

behind="$(git rev-list --count HEAD..origin/main)" || { echo "REFUSING A VERDICT: behind count UNKNOWN (not 0)" >&2; exit 1; }
if [ "$behind" -eq 0 ]; then
  # The merge-base IS origin/main, so an overlap is empty by construction and proves
  # nothing. A stale tree committed straight onto the tip lands exactly here: audit
  # the tree against main directly (two-dot).
  tree_diff="$(git diff origin/main HEAD)" || { echo "REFUSING A VERDICT: git diff origin/main HEAD FAILED" >&2; exit 1; }
  printf '%s\n' "$tree_diff" | awk '/^-/ && !/^---/'   # every line main HAS and this tree does not
  exit 0
fi

MB="$(git merge-base HEAD origin/main)" || { echo "REFUSING A VERDICT: git merge-base FAILED — fetch, then re-run" >&2; exit 1; }
# Checked temp files, not `comm <(...) <(...)`: process substitution DISCARDS the inner
# exit status, so an unavailable ref would render as an empty overlap. LC_ALL=C on both
# sides: `sort` collates by locale while `comm` compares bytes.
head_files="$(mktemp)"; main_files="$(mktemp)"; hunks="$(mktemp)"
trap 'rm -f "$head_files" "$main_files" "$hunks"' EXIT
git diff --name-only "$MB"..HEAD | LC_ALL=C sort > "$head_files" || { echo "REFUSING A VERDICT: branch name list FAILED" >&2; exit 1; }
git diff --name-only "$MB"..origin/main | LC_ALL=C sort > "$main_files" || { echo "REFUSING A VERDICT: main name list FAILED" >&2; exit 1; }
OVERLAP="$(LC_ALL=C comm -12 "$head_files" "$main_files")" || { echo "REFUSING A VERDICT: comm FAILED" >&2; exit 1; }

# An EMPTY $OVERLAP must stop here: a bare `--` pathspec matches EVERYTHING and would
# silently widen the diff back to every changed file.
if [ -z "$OVERLAP" ]; then echo "no overlap — merely behind; merging origin/main is the repair"; exit 0; fi
# shellcheck disable=SC2086  # $OVERLAP is a deliberate multi-path pathspec
git diff "$MB"..HEAD -- $OVERLAP > "$hunks" || { echo "REFUSING A VERDICT: overlap hunks FAILED" >&2; exit 1; }
awk '/^-/ && !/^---/' "$hunks"   # every removed line in a file main also changed: read each against main's version
```

If every removed line is explained by the branch's stated change, merge `origin/main` in (a real merge, never a rebase of a published branch) and re-run the failing suite. If any is not, you are in the stale-tree case and the merge is forbidden. **Never answer this question with a whole-file filter** (`git diff --diff-filter=D`, or `select(.status == "removed")` in the API): the reverts this rule catches happen INSIDE files that still exist, so the filter returns EMPTY on a genuine stale tree and routes it onto the forbidden merge.

| question | is file overlap the test? | why |
|---|---|---|
| "is this branch's diff REVERTING main-side work?" | **yes** — a sound pre-filter | a revert must touch a file `main` changed |
| "has `main` FIXED something this branch still CONTAINS?" | **no** — blind to it | a repo-wide guard reads a file the branch merely contains |

### `mergeable` is about a (head, base) PAIR — and EITHER half can be stale

GitHub computes `mergeable` for a pair, caches it, and both halves drift: the head goes stale the familiar way (read the SHA from the API and re-read it immediately before acting), and the BASE goes stale too — on a stacked PR that is the common case, because the base is another live branch moving all day. Measured in a fleet repo (2026-09-01): a stacked PR read `mergeable=false` / `dirty` against a base tip that had since moved twice; `git merge-tree` against the base's actual tip was clean. "Resolving" that phantom conflict would have meant a rebase or base change — the one thing a stack must not get. So neither value is a fact about the current trees: `true` means "no textual conflict, possibly against a stale pair", `false` may only mean "the base moved". The fact is `git merge-tree` on two SHAs you resolved yourself:

```bash
git fetch origin
git merge-tree --write-tree "$(git rev-parse origin/<base-branch>)" "$(git rev-parse <head-sha>)"
```

A non-zero exit, or conflict markers in its output, is a real conflict. Anything else is a cache.

### A CLEAN auto-merge is a warning sign on an append-only structure

`mergeable=true` means "git found no textual conflict" — nothing more, and on an append-only structure it is evidence of a specific failure. When two branches both APPEND to the same growing literal, git sees two non-overlapping additions and takes both: measured in a fleet repo (2026-09-01), two PRs fixing the same red by adding the same allowlist key auto-merged cleanly and wrote the key TWICE — legal (last wins), lint-clean, and invisible to every assertion because the two entries agreed. A second shape the same day: one side added a MEMBER to a set while the other added a mapping declared total over that set; neither touched the other's lines, and the merged mapping was missing a required key — caught only because a test ASSERTED the exhaustiveness.

| shape | git sees | caught by |
|---|---|---|
| both sides APPEND to one structure | nothing — non-overlapping additions | nothing mechanical; only review |
| one side adds a MEMBER, the other a mapping TOTAL over members | nothing — different lines or files | a test, IF the totality is asserted |

The generalisation: **a clean merge is dangerous whenever two sides edit the same INVARIANT through different lines or files.** If a structure must be total over another, assert it — that assertion converts the class from invisible to caught. Allowlists, registries, dict/list literals that only grow, `__all__`, enum members, fixture tables, `.d/` fragment directories: whenever two branches both append, expect a clean merge and a duplicate. After any merge or rebase that touches one, read the STRUCTURE, not the merge result — the cheap check is a count (`grep -c '"<the key you added>"' <file>` must print `1`), the general one is diffing the structure's key set against `main`'s and confirming the difference is exactly what your branch intended to add.

**Why these rules keep being re-broken**: a rule written down correctly gets implemented with a cheaper lookalike that reads as the same question — an ancestry range standing in for content, a whole-file filter standing in for deletion hunks. The lookalike wins because it is the one that is easy to run. **If a check's prose says "hunks", the command printed under it must produce hunks.**

## Review-finding handling

- Read each finding carefully. If valid, fix the code and push. If you believe a finding is a false positive, stop and escalate it with specific evidence; do not treat your own explanatory comment as permission to merge.
- **Quote the reviewer's fix proposal VERBATIM in the fix-round brief.** Every HIGH and `DESIGN_CONFLICT` in an agent-review verdict carries a collapsible **Fix proposal** block (`Goal:` / `Change:` / `Guard test:` / `Do not:`) written for the agent doing the next round. Paste it into the fix brief as-is rather than re-deriving the mechanism from the finding text — re-deriving is how a per-instance patch gets written where the proposal named the structural fix. Read `proposal_confidence` first: `low` means "verify the premise before acting", never "skip the verification". A missing proposal is a reviewer-contract failure, not permission to guess. A `DESIGN_CONFLICT` proposal carries 2-3 OPTIONS, each with a `Cost:` line — the escalation lists them WITH their costs, and the agent never picks one because it looks more conservative.
- **Escalate in the PR thread**: post a top-level GitHub PR comment starting with `USER DECISION REQUIRED:` so the GitHub notification stands out from routine PR traffic. GitHub notifications are the default alerting channel.
- **Human review comments are part of the merge gate**: respond on the PR with concrete evidence, push fixes, keep monitoring until every blocker resolves.
- **Batch review fixes into ONE push per round** — each push voids the standing verdicts and burns a full CI round for the shared runner pool.

## Review engine awareness

- The PR review comment states which engine produced it. Note which engine reviewed; if the engine changes between cycles, mention this explicitly.
- Canonical reviewer cascade (operator directive 2026-09-22): codex → grok → claude → claude2 → claude3 → claude4. Reviewer-CLI outages are triaged per `docs/reviewer-healthcheck-triage.md`.

## Merged-work remediation & ownership

- **No auto-reverts of merged work**: when a PR merged past a procedural gate (raced/overwritten verdict, pending check at merge time, label hole), re-verify the merged SHA in place — rerun the real checks on it — and escalate any remaining genuine defect with a `USER DECISION REQUIRED:` comment naming it, then fix forward off `main` with the full review cycle. A revert requires the operator's explicit request or an operator-confirmed production breakage; it goes through the normal PR gates — never a direct push to `main`. (This replaced an earlier "wrongful merge = immediate revert" protocol after it twice reverted GOOD merges over procedural gate races.)
- **Own PRs through merge**: keep watching CI, fix failing checks, address agent-review findings, answer review comments and requested changes, resolve merge conflicts, update the branch as needed, rerun checks. Do not abandon a PR with unresolved findings or unanswered change requests.
- **An idle PR transfers ownership**: when the branch's last commit AND the worktree that holds it are both idle for more than 1 hour, any agent may take the PR over completely: fix, push, merge.
  - **Read the clock right before acting**, with `python3 scripts/pr_ownership_cli.py <pr> --idle-takeover-check`, and the lease with `python3 scripts/pr-writer-lease.py status <pr>`. The PR's `updatedAt` is not the clock: a comment or a label moves it. Where the repo lacks either script, the hour cannot be proved: ask the owner to hand the PR over, and never take it on a date read by eye.
  - **Your own push is not a peer's.** The check attributes the head as `OWN` (the PR is already yours: act), `FOREIGN` (the hour applies) or `UNKNOWN` (no push record: treated as `FOREIGN`, and reported as unknown, never as a peer's push). Every agent commits under the same identity, so the commit's author proves nothing.
  - **The merge gate does not change**, and a live lease is never taken by force. Before every push, read again that the PR is open and the lease is free; when the owner comes back, stop and hand over.
  - Why: a PR left to an owner who does not return blocks its work for good, while `main` moves on under it.
- **Resolving merge conflicts**: preserve the latest intended changes from every affected agent or branch; do not drop someone else's work to force a fast merge.
- **Never revert or rescope original PR-branch work**: initial commits — design decisions, feature implementations, the core problem the user wanted solved — are user-approved and must not be reverted, dropped, split out, or "narrowed" to reduce diff size. If a reviewer asks for scope reduction on original work, escalate. Agents MAY revert their own follow-up fix attempts that turned out wrong. (A production regression followed an own-pr agent reverting validated chart fixes and reconciliation tests.)

## Reading command output

- **Never pipe a command whose exit code matters into `tail`/`head`/`grep`.** You get the FILTER's status, not the command's: a check that printed `FAILED` has reported `rc=0` this way, and a failed `git pull` has read as success while the ref never moved. Capture the status bare (`out="$(cmd)"; rc=$?`), then read the output separately — or run under `set -o pipefail` when a pipeline is unavoidable.
- **Do not hand-write a shell polling loop for "is this PR ready yet".** The own-PR daemons (`scripts/claude-own-pr-daemon.sh`, `scripts/codex-own-pr-daemon.sh`) already drive open PRs through the merge gate; a hand-rolled loop duplicates them and has broken in three distinct ways in one session — order-dependent waits, a `pgrep -f` pattern that matched the loop's own command line, and zsh not word-splitting an unquoted variable. When a one-off wait is genuinely needed, poll one combined read every few minutes (the GitHub API budget is shared by every session on the account) and read status fields, never a pattern-match over a process list.

## Post-merge

After every successful guarded merge, immediately run the sequence in `docs/post-merge-sequence.md` — without asking. The shared checkout does not auto-update after a remote merge; without the sequence, local state is stale and any locally-built runtime keeps running old code.

## Self-hosted runners

Runner labels, machine locations, and maintenance procedures are consumer-specific — keep them in the consumer's own documentation, not here. Two fleet-wide rules: restart runners only through a drain-first harness (never raw `svc.sh`/`pkill`/`launchctl` on a runner that may be mid-job), and remember a saturated host starves every repo sharing the pool.

## CI logs

Visible on GitHub at the PR checks page — click "Details" next to each check.

## Hstack-synced paths

Bugs in hstack-managed files (anything listed in `.hstack-rendered-hashes.json`, e.g. `scripts/`, safety hooks, rendered CI workflows) must be fixed upstream in the hstack meta-repo first. Consumer-only patches get clobbered on the next `hstack sync`; when a downstream patch is unavoidable, file the hstack issue first and mark the PR body `Mitigates hstack#<N>`.
