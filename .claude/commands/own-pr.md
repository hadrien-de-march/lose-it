# Own PR Through Merge

Use this workflow when the user gives you a PR number or URL and wants the agent to own the branch through review, CI, follow-up fixes, and merge without another prompt on each cycle. The same prompt is consumed by both the Claude executor (`claude --dangerously-skip-permissions -p "/own-pr <pr>"`, driven by `scripts/claude-own-pr-daemon.sh`) and the Codex executor (`codex exec` driven by `scripts/codex-own-pr-daemon.sh`); references below to "the agent" / "this loop" mean whichever one is currently active. Executor-specific paragraphs are explicitly labeled.

Accepted trigger phrasings include:

- `own-pr 1452`
- `own pr 1452`
- `own PR 1452`
- `own PR https://github.com/.../pull/1452`
- `own pr daemon 1452`
- `own pr daemon https://github.com/.../pull/1452`
- `own PRs 1452 1453 1454`
- `own PRs` followed by a pasted multiline list of PR numbers and URLs
- `own all PRs to merge all`
- `start own-pr daemon`
- `start own-pr daemon for all open PRs`

<!-- BEGIN AGNOSTIC CORE: own-pr — kept in sync with templates/scripts/legacy/codex-own-pr.sh.bak via tests/test_own_pr_core_contract.py -->
## Goal

Take one PR from its current state to one of two terminal states:

1. `merged`
2. `blocked on explicit user decision`

## Operating Contract

- Work from a dedicated worktree, never from the repo's shared primary checkout
- Treat `AGENTS.md` and `CLAUDE.md` merge-gate rules as mandatory
- Before doing write work, claim or validate the shared PR writer lease. If
  `HSTACK_PR_WRITER_LEASE_TOKEN` is already set by a daemon/wrapper and
  `HSTACK_PR_WRITER_LEASE_PR` is empty or equals `<pr>`, first validate it with
  `python3 scripts/pr-writer-lease.py check <pr> --token "$HSTACK_PR_WRITER_LEASE_TOKEN"`;
  if that check passes, continue under the inherited lease without reacquiring
  and without treating its Claude/Codex daemon holder as a conflict. If no valid
  inherited token exists, choose the form by how long you write:
  - **One-shot write (a push, a single commit+push) — use `run`:**
    `python3 scripts/pr-writer-lease.py run <pr> --owner <agent-slug> -- git push origin HEAD:<branch>`.
    It acquires, runs the command with the lease env exported, and ALWAYS
    releases, all in one process: the command never runs when acquisition
    fails, the recorded owner is alive for exactly as long as the command,
    and no token has to survive into a later (fresh) shell (hstack#1857).
  - **Long-held lease (a whole session in ONE long-lived shell):**
    `lease_env="$(python3 scripts/pr-writer-lease.py acquire <pr> --owner <agent-slug> --engine ${OWN_PR_DAEMON_ENGINE:-manual} --holder-kind manual --owner-pid "$$" --format shell)" && eval "$lease_env"`.
    Gate on the ASSIGNMENT's status, never on a bare `eval "$(… acquire …)"`:
    the assignment inherits `acquire`'s exit code, whereas `eval ""` returns 0,
    so the bare form pushed UNLEASED whenever acquire printed nothing (a
    branch name passed as `<pr>`, a missing script). A failed shell-format
    acquire also prints a line ending in `false`, so even the bare form now
    fails — but do not rely on output you have not checked. The token lives
    ONLY in that shell's environment: every Bash tool call that is a fresh
    shell has lost it, so acquire, write and release must run in the same
    shell (or use `run`).
  `--owner-pid "$$"` is MANDATORY on a manual acquire: without it the lease
  records the python3 acquire subprocess (dead the moment the eval returns),
  so the lease is immediately stealable by any other writer and
  `heartbeat-loop` exits rc=3 (dead owner) instead of warming it
  (hstack#1174; the 2026-05-22 lease-thrash incident is the same shape).
  If the lease check/acquire is blocked by a different holder, stop and switch
  to read-only monitoring. Release only a lease this process acquired manually
  with `python3 scripts/pr-writer-lease.py release <pr> --token "$HSTACK_PR_WRITER_LEASE_TOKEN"`;
  inherited daemon/wrapper leases are released by their owning cleanup path
  unless explicitly handed off. To keep a LONG-held lease warm, the ONLY
  sanctioned form is the self-terminating subcommand
  `python3 scripts/pr-writer-lease.py heartbeat-loop <pr> --token "$HSTACK_PR_WRITER_LEASE_TOKEN" &`
  — it exits when the lease is released/taken over or its recorded owner PID
  dies, and stops at `--max-seconds` (default: the lease TTL). The owner-dead
  exit keys on the PID recorded at acquire time — which is why the manual
  acquire above MUST pass `--owner-pid "$$"`; on a lease recording a dead
  acquire-subprocess PID the loop exits rc=3 immediately. NEVER hand-roll
  `while true; do … heartbeat …; sleep …; done &`: backgrounded shell loops
  are orphaned to PID 1 when the session ends, observe no terminal state, and
  beat forever (one ran 15 days past QTP #2477's merge; the PreToolUse hook
  now blocks that shape).
- **Push through `scripts/pr-push.sh <remote> <branch>` (e.g. `origin HEAD`), not a bare `git push`, alongside the writer lease above.** It forwards every argument to `git push` unchanged and additionally records `(repo, branch, sha, session-id, timestamp)` for a push that PROVABLY moved a ref — the mechanism CLAUDE.md's PR Merge Discipline "Anti-Treadmill Harness" (Rule 7) needs to read a stalled PR's last-commit age back as OWN (your own echo — act on it) rather than mistaking your own subagent's push for a live peer's. See `scripts/pr_push_record.py`'s module docstring for the full contract; the mechanism is opt-in per consumer (`pr_push.record_dir` in `.hstack.yaml`) and no-ops harmlessly when unconfigured. Recording ALSO needs a session identity: an interactive Claude session gets one automatically (`CLAUDE_CODE_MESSAGING_SOCKET`, inherited by every subagent it spawns); the codex own-PR daemon and any other non-Claude caller should export `HSTACK_SESSION_ID` to a stable per-session value before pushing, or the push still succeeds but is not recorded (a `WARNING`, never a failure — the wrapper never turns a successful push into a script error over this). **Before it pushes, the wrapper also runs the cheap static `quality` checks** (`scripts/pr_push_static_preflight.py`: size caps, fragment shapes, directive and programme registries, generated maps; the list is `pr_push.static_preflight` in `.hstack.yaml`) against `HEAD`, because a head that fails one reaches CI, fails there, and the repair push voids its review verdicts. A failing check REFUSES the push (exit 3), naming the check, its output and the command to reproduce it; fix it, commit and push again. A check whose script this repository does not ship is skipped by name (a `SKIP` line), never counted as a pass; a check that cannot start or times out refuses. Dry runs, deletions and tags-only pushes skip the preflight. `PR_PUSH_STATIC_PREFLIGHT=off` skips it for ONE push and says so on stderr; use it only to hand off a head that is red on purpose.
- **Every background poll loop MUST be bounded.** Two terminal conditions,
  both mandatory: (a) a hard deadline (`--max-seconds`, a loop-iteration cap,
  or an explicit end timestamp — never `while true`/bare `until` alone), and
  (b) terminal PR states stop the loop — a MERGED/CLOSED PR is terminal for
  every poll on it (`gh pr view <pr> --json state`). Polling a field that is
  null on merged PRs, like `.mergeable`, without checking `state` spins
  forever: an orphaned `until [mergeable=true/false]` loop polled merged QTP
  #2218 every 8 s for 22 days (~240k GitHub API calls).
- **Wait with ONE shell loop that exits on the event, never with an agent that wakes on a timer.** The loop
  ends only on a test summary, a verdict, a merge, a failure or its hard deadline (the bullet above), and prints
  nothing in between. It polls every 60-120 s, never faster (hstack#4872): every poll spends the REST bucket the
  account shares with every session, janitor and scaler, which reached 0 twice on 2026-11-25, and the `gh` wrapper
  answers an identical GET inside 60 s from its cache anyway. An agent that wakes
  to report "waiting" re-reads its whole context each time (measured 2026-11-19 in a consumer repository: about 15 such wake-ups in one session).
  A dormant waiter is left alone, never stopped and restarted: a cold wake re-writes the prompt cache (measured
  2026-11-19 in a consumer repository: 1.32 % of the weekly limit lost to one TaskStop sweep that woke 15 finished agents).
- **Running as a SUBAGENT, wait as the agent rules' "A subagent waits in the foreground" bullet says.** Where the
  SubagentStop hook is registered and `$HSTACK_SUBAGENT_STOP_WAIT` is not `off`: one background command that exits
  on its event or its deadline, then end the turn, and the hook wakes you. Everywhere else, and after the 12th
  wake-up: foreground Bash calls of at most 150 s each, each the only call of its turn, and never end the turn on a
  running command. Never wait on Monitor.
- Before editing files, inspect the live coordination signal:
  - `python3 scripts/coordination_fragments.py --list-remote` — per-branch active-claim fragments, one file per branch, no shared edit point. Drop your own fragment at `coordination/current_actions.d/<branch-slug>.md` before doing substantive edits.
  - `gh pr list --state open --json number,title,headRefName,body` — open-PR overview (the `--json` form is required because default `gh pr list` does NOT include the body, where each PR's scope lives).
  - `coordination/requests/` — asks addressed to your role.
  See `coordination/CURRENT_ACTIONS.md` for why active claims are per-branch fragments and not a shared file.
- If a follow-up fix touches paths outside the current owner's scope, file the required coordination requests as part of the same ownership loop
- Refuse fork-based PRs unless the wrapper has been extended to push back to the contributor head safely
- Refuse dirty worktrees before switching PR branches
- When a run needs to open a PR, it must be ready-for-review immediately; do not create a draft PR, do not pass `--draft`, and do not use drafts for scratch work, because `Agent PR Review` skips drafts. The CLI hook `scripts/claude-block-dangerous.sh` refuses `gh pr create --draft` / `gh pr create -d` outright, and both own-pr daemons auto-heal any open draft within one poll (convert to ready + stamp `do-not-merge`) — the doc-only rule was bypassed once (hstack#917) so the mechanical layers are now the enforcement gate
- **WIP / "not ready to merge yet" intent → do not open the PR yet; if it must exist held, the hold is the OPERATOR'S.** The `do-not-merge` label is OPERATOR-APPLIED ONLY: an agent may add it solely when the operator has explicitly instructed a hold on that specific PR (operator directive 2026-07-14 — an agent session blanket-held every open PR "for safety", and a hold on all PRs is a hold on none). Never self-apply it as a general precaution. When present, the label blocks every automated merge path (`guarded-gh-pr-merge.sh`, agent-review-driven merges, daemon orchestration) while still letting `Agent PR Review` run, CI execute, and humans review; the operator removes it when ready. **Drafts are NOT the WIP signal** — they hide the PR from review and silently bypass the merge gate's intent contract
- If a PR is not ready for review, do not open it yet; if it should not proceed, close it. If a draft PR is opened by mistake (or by a tool path that bypasses the hook), do NOT convert it to ready-for-review yourself — a manual conversion skips the heal-stamp and the now-ready PR could flow through automated merge paths without ever being operator-released. Leave it to the daemon auto-heal, which within one poll converts it AND stamps `do-not-merge` on the healed draft (the ONE automated application of the label: a healed draft is by definition not operator-released). If you need it moving sooner, ask the operator to convert and release it. In a repo whose BASE `.hstack.yaml` sets `pr_policy.draft_hold: result_pr`, a research result PR is a draft on purpose: the daemons leave it alone until it has been idle for a day (then they flag it, they do not convert it), and you do not convert it either.
- **Never arm GitHub server-side auto-merge.** `gh pr merge --auto` is fire-and-forget: the merge intent lives on the SERVER, so stopping or killing the owning agent does NOT stop the merge — it fires unattended when CI goes green, even after you `TaskStop` the agent to amend the PR (hstack#1014: an un-amended PR auto-merged minutes after the owning agent was killed). It also bypasses the `do-not-merge` hold gate. The CLI hook `scripts/claude-block-dangerous.sh` refuses `gh pr merge --auto` outright. Drive the cancellable **poll-then-atomic** merge instead: poll until `ci` + `Agent PR Review` are green and `pr-merge-preflight.sh` is rc=0, then merge in-process with `bash scripts/guarded-gh-pr-merge.sh <pr>`. Because that merge runs in your process, stopping the agent genuinely stops the merge — merge intent stays tied to agent liveness. As defense-in-depth the guarded merge itself now enforces a tests-green gate (hstack#1182): every non-agent-review check on the current head must be COMPLETED with SUCCESS/SKIPPED/NEUTRAL AND a test-aggregate check (`ci` / `CI gate`, configurable via `<PREFIX>_TESTS_GREEN_PRESENCE_CHECKS`) must be COMPLETED+SUCCESS — so even a direct chokepoint call cannot merge while lanes are pending/failed, including when a review verdict already exists (e.g. dispatch-triggered or parallel-review runs). It also pins the merge with `--match-head-commit <validated head>` so a force-push racing the merge is refused by GitHub itself. The gate refusing is NOT a reason to bypass — wait for the lanes or fix them
- **Hold-before-merge mode.** When a PR should be owned through CI + `Agent PR Review` (fixing findings by severity) but stop short of the final merge — e.g. the operator wants to amend the PR or run the final merge themselves — the OPERATOR applies the `do-not-merge` label, or explicitly instructs you to apply it to that specific PR (never self-initiated). Every merge path then holds (`guarded-gh-pr-merge.sh` / `pr-finish-deferred-merge.sh` return `held=do-not-merge` rc=9), and you surface "ready to merge — held by do-not-merge for operator hand-off" rather than merging. The operator removes the label and runs the final merge when ready. If you ever armed auto-merge before realizing a hold is needed, cancel it with `gh pr merge <pr> --disable-auto`
- For hstack behavior-change PRs, add one fragment under `changelog.d/<short-slug>.<section>.md` instead of editing `CHANGELOG.md` directly, then run `python3 scripts/changelog_fragments.py --check` before pushing
- Fix valid review findings and CI failures without asking
- Keep watching the PR until checks have actually started and completed
- **STEP 0 of every wake-up: probe the PR for conflicts FIRST, before reading review comments or planning fixes.** One command:

  ```bash
  gh pr view <pr> --repo <owner/repo> --json mergeable,mergeStateStatus --jq '"mergeable=\(.mergeable) state=\(.mergeStateStatus)"'
  ```

  If `mergeable=CONFLICTING` or `state=DIRTY`: stop everything else, run the Conflict & Stale-Base Discipline workflow, then resume. Do NOT push fixes onto a conflicted base. **Plain `state=BEHIND` with no conflict is NOT a stale-base trigger — a BEHIND branch merges fine as-is; never merge-base or rebase merely because `main` advanced (anti-treadmill: any push voids the current head's CI + review verdicts and burns a full round for every open PR on the shared runner pool).** (Do NOT trigger on `state=BLOCKED` — on GitHub that means missing approvals or pending protected checks, NOT a stale base; merging main on a `BLOCKED` branch is needless churn.) **This probe is a conflict / branch-protection check ONLY — `mergeable=MERGEABLE` / `state=CLEAN` is NOT a CI-green signal and NEVER authorizes a merge.** The merge gate is either the classifier reaching `clean_pass` (all required checks green), or the validated strict-MEDIUM `medium_only_defer` route (the Agent Review check intentionally remains failed while its deferred-medium tracker is verified), plus `bash scripts/pr-merge-preflight.sh <pr>` returning rc=0 — gate on those, never on a bare `mergeable=MERGEABLE`. (QTP #2531: merged at `state=UNSTABLE` while a required check was still `IN_PROGRESS`, reading `mergeable=MERGEABLE` as permission to merge.)
- Merge immediately once the CI checks are green, all blocking review findings are resolved **or validly deferred**, and the branch is conflict-free — via `bash scripts/guarded-gh-pr-merge.sh <pr>`. Note the strict-MEDIUM path does NOT require the `Agent PR Review` required check to be green: a validated medium-only deferral leaves that check `COMPLETED`/`FAILURE`, and the guarded gate is what EXEMPTS it after validating the cross-link. Do NOT wait for the review check to turn green on a deferred MEDIUM — green is reachable only through the prohibited in-parent MEDIUM fix. **With the canonical default `review.medium_blocks_merge: true`, a MEDIUM blocks the merge UNLESS a VALIDATED medium-only deferral discharges it — defer it and merge; do NOT grind MEDIUMs in-parent (hstack#1381). When the BASE config explicitly sets `review.medium_blocks_merge: false`, HIGH=0 merges regardless of MEDIUM/LOW counts because MEDIUM is advisory (hstack#1301).** Only HIGH and `DESIGN_CONFLICT` are ever mandatory in-parent fixes, and a head that carries a HIGH also fixes its MEDIUMs in the same push (`review.fix_mediums_with_high`, default `true`; see the `high_findings` row). The same policy applies to the agent's own pre-push self-review; advisory-only findings must not trigger churn.
- **Anti-treadmill harness (merge cadence on a shared runner pool).** Merge at FIRST full green or validated strict-MEDIUM terminal gate: the moment the CI aggregate is green AND the current-head agent-review verdict is either green OR a strict-MEDIUM failure has a validated deferral, run the guarded merge NOW — any push voids both verdicts and restarts the round. The failed Agent Review row intentionally remains red after a valid strict-MEDIUM deferral; waiting for it to turn green would require the prohibited in-parent MEDIUM churn. A BEHIND branch merges fine as-is: never merge-base or rebase on main-advance without a REAL conflict (`mergeable=CONFLICTING`/`state=DIRTY`) or a fix the PR genuinely needs from `main`. Batch every review-finding fix into ONE push per round — N partial pushes = N cancelled runs + N voided verdicts + N review re-runs on the reviewer-CLI budget. Never spawn CI runs to probe state; read the existing run's logs instead. When choosing which PR to drive, the priority order is: `ultramerge`-labeled first, then normal PRs oldest-first, then deferred-finding follow-ups by severity HIGH > MEDIUM > LOW. (Measured when violated: every unnecessary push burns a full CI round for every open PR on the shared pool — 4-10 review rounds per PR in one morning.)
- **Re-confirm the PR is still OPEN before EVERY push.** Run `gh pr view <pr> --repo <owner/repo> --json state` immediately before pushing: a parallel session may have superseded the PR (closed it and opened a successor). Pushing to a superseded/closed branch only feeds the push-triggered backstop workflow, not the PR's CI — the push is wasted and can collide with the successor's owner. Together with the writer lease this enforces one PR = one owner.
- **Expect run cancellations after a blocking verdict.** When an agent-review verdict returns HIGH>0 or DESIGN_CONFLICT>0 on a non-ultramerge PR, the PR's other in-flight CI runs are cancelled deliberately (the review-block cancel, `ci-review-block-cancel`): the head cannot merge until a new push anyway, so finishing those runs would only burn shared pool slots. Read those cancellations as the review gate acting, NOT as CI infrastructure failures — do not re-trigger the cancelled runs on that head; fix the findings and push once.
- **No auto-reverts of merged work (operator directive 2026-07-14).** A merged PR later found to have slipped a procedural gate (raced/overwritten verdict, pending check at merge time, label hole) is re-verified IN PLACE — rerun the real checks on the merged SHA — and any remaining genuine defect is escalated with `USER DECISION REQUIRED:` naming it. Create a revert PR ONLY on the operator's explicit request or an operator-confirmed production breakage (`scripts/revert-bad-pr-merge.sh --operator-requested <pr> [reason]`); it goes through the normal gates, never direct to `main`. (The retired auto-revert protocol twice reverted GOOD merges.)
- **Pace a superseding fix-push so it doesn't cancel an almost-green prior run.** Before you push a fix commit that supersedes the in-flight run on the current head, run `bash scripts/ci-pacing-wait.sh <pr> || true`. On a consumer with `cancel-in-progress: true` (e.g. QTP's forked `ci.yml`), a push landing while the prior commit's run is still finalizing (its required lanes already green, only the cosmetic `ci` aggregate pending — which can sit queued minutes behind the saturated heavy lanes) stamps that prior run `cancelled` even though it passed. That `cancelled-after-pass` badge is benign for the merge gate (it reads only the current head's rollup) but produces a noisy `cancelled → cancelled → success` check history operators misread as a stuck PR. The helper is **bounded + fail-open**: it waits only when the required lanes are already terminal (never blocks a push while real work is running), caps the wait (`CI_PACING_WAIT_TIMEOUT_SECONDS`, default 150s), and exits 0 on any error/timeout so it can never block a push. It does NOT touch CI concurrency, runners, or the merge gate — it only avoids superseding a run that was seconds from a clean verdict. (Root-caused on QTP #3890; the saturation tail beyond the cap needs a second runner host, not this helper.)
- If you need a user decision, escalate in a top-level PR comment so GitHub notifications alert the user
- **Don't close legacy `Follow-up <severity> from #N` PRs you didn't create.** PRs whose title starts with `Follow-up MEDIUMs from #` or whose head branch matches `medium-followup-from-<N>` / `<N>-medium-followup` are legacy tracking threads for deferred review findings (the pre-A1b shape). An empty-draft state with a failing `empty-pr-detection` CI is a legacy "MEDIUMs identified, fix not started yet" placeholder. Even when one looks abandoned, escalate to the user before closing instead of closing unilaterally. The current Rule 3 workflow below files a `deferred-medium` tracking ISSUE (not a stub follow-up PR), and `a follow-up PR` produces the real-fix PR; but legacy empty drafts created under the old workflow MUST NOT be closed by passing agents (hstack#395 — an agent closed two such PRs in QTP on 2026-04-29 thinking they were broken anti-pattern; the user pushed back and they had to be reopened). Combine the rules as: *don't OPEN stub follow-ups from now on (file a `deferred-medium` issue instead, Rule 3); don't CLOSE legacy empty-draft follow-ups even if you walk past one.*
- **Watch for flip-flop patterns across review rounds.** If 3+ rounds keep finding HIGH issues on the same file+function+lever, OR a fix reverts a value an earlier commit in this same PR set, OR the reviewer keeps surfacing NEW opposite-direction failure modes after each fix (e.g. a threshold that's "too strict" one round and "too loose" the next), STOP. Do NOT push another tweak on the contested lever — the shape of the solution is wrong, not the parameter value. Escalate via `USER DECISION REQUIRED:` with a cycle-by-cycle table and a redesign proposal, per the **Step-Back Discipline** section in `CLAUDE.md`. Threshold tuning on an ambiguous single signal cannot converge; the answer is usually a second independent signal (different endpoint, different code path, stored prior state) — or escalation. Never silently merge an oscillation and promise a follow-up.
- **Stay on scope — do NOT carry fixes for other PRs/components into the current PR.** The PR's title + description is a contract with the reviewer; pushing a hunk that fixes a DIFFERENT ticket or modifies a DIFFERENT component than the PR's stated target produces `DESIGN_CONFLICT` (auto-escalates) or HIGH on the unrelated hunk. Triggering signals (one is enough): (a) hunk touches files NOT named in the PR title/description; (b) hunk fixes a bug filed under a different PR number; (c) hunk targets a different daemon/component than the PR (e.g. PR is codex daemon, hunk is bash daemon); (d) "while I'm here…" cleanup unrelated to the PR's findings; (e) you're about to write "also includes" / "additionally addresses" in the commit message. **When triggered:** discard the hunk from the in-flight branch (`git diff --cached --binary --no-ext-diff --no-textconv --no-color --no-relative --unified=3 --src-prefix=a/ --dst-prefix=b/ -- <paths> > <scratch>.staged.patch && git diff --binary --no-ext-diff --no-textconv --no-color --no-relative --unified=3 --src-prefix=a/ --dst-prefix=b/ -- <paths> > <scratch>.unstaged.patch && git restore --source=HEAD --staged --worktree -- <paths>`, which saves the staged and the unstaged changes as two patches and discards both, so a staged hunk survives even when the worktree matches HEAD (hstack#5109, hstack#5473), or `git reset --mixed HEAD~1`; NEVER `--hard`, and never `git stash`: its list is shared by every worktree and the agent Bash hook refuses it); if already pushed, `git push --force-with-lease` back to the last legitimate commit; `git checkout -b <new-branch> origin/main`; re-apply the hunk from the repository root (`ls <scratch>.staged.patch <scratch>.unstaged.patch > /dev/null && { test ! -s <scratch>.staged.patch || git apply --index <scratch>.staged.patch; } && { test ! -s <scratch>.unstaged.patch || git apply <scratch>.unstaged.patch; }`); open a separate PR. **OK to add to in-flight PR:** test/docstring asked for by THIS PR's own findings; CI-typo from THIS PR's own diff; missed `hstack sync` mirror under `src/hstack/resources/`. Full rules in `CLAUDE.md` "PR Scope Discipline (CRITICAL)". Origin: hstack #780 round-3 (DESIGN_CONFLICT from bash-daemon hunks on a codex-daemon PR); #790 round-5 (near-miss, fix reverted before second cycle, opened as #792 separately).

- **Quote the reviewer's `fix_proposal` VERBATIM in the fix-round brief.** Every HIGH and every `DESIGN_CONFLICT` in an agent-review verdict carries a collapsible **Fix proposal** block under its bullet: a ready-to-run prompt with `Goal:` / `Change:` / `Guard test:` / `Do not:` parts, written for the agent that does the next round. Paste that block into the fix brief as-is rather than re-deriving the mechanism from the finding text — re-deriving is how a per-instance patch gets written where the proposal named the structural fix. Read `proposal_confidence` first: `low` means "a hint — verify the premise before acting on it", never "skip the verification". `_(no fix proposal supplied by the reviewer)_` and a `reviewer-output defect` line are both reviewer-contract failures, not permission to guess: fix the finding on its own evidence and say in the PR thread that the proposal was missing. A `DESIGN_CONFLICT` proposal carries 2-3 OPTIONS instead of one prompt, each with a `Cost:` line, so the `USER DECISION REQUIRED:` escalation lists the options WITH their costs and the operator's answer maps 1:1 onto an executable prompt — never pick one option yourself because it looks safer or more conservative.

## Wake-up Decision Tree (RUN FIRST after Step 0 — every wake-up, before planning ANY fix)

This is the deterministic classifier that maps the latest Agent Review verdict to exactly one action. Run it before reading findings in detail, before drafting any commit, before any `git add`. If your intuition says "fix what the reviewer flagged" while the classifier says "defer + merge", the classifier wins — that intuition is the systemic violation pattern this section exists to eliminate.

**The canonical classifier (machine-readable).** At every wake-up, after Step 0's stale-base probe, call:

```bash
python3 scripts/own_pr_review_state.py <pr> --repo <owner/repo>
```

The script emits one of the states below on stdout (with a one-line rationale on stderr) and exits 0 on success, 2 if the PR cannot be classified. Route by the state:

| State | Meaning | Required action |
|---|---|---|
| `dirty_no_runs` | Checked FIRST, before any verdict or run is read: GitHub reports the head `mergeable=CONFLICTING` or `mergeStateStatus=DIRTY`. GitHub runs no `pull_request` workflow on a conflicting head, so no CI and no Agent Review will ever start on it: this is NOT a review stall. `--json` names the base (`base_ref`), the `action`, and the `conflicting_files` from a local `git merge-tree` of the head and the base tip GitHub answered (`base_sha`), when both commits are already in the checkout (`conflicting_files_unavailable` says why when they are not, on stderr too; no fetch is made). `mergeable=UNKNOWN` (GitHub still computing) is NOT this state: the verdict route runs and its rationale names the unknown | **Resolve the conflict, do not wait for a review.** Run the Conflict & Stale-Base Discipline workflow: `git fetch origin <base>`, `git merge origin/<base> --no-edit` in the PR worktree, keep both sides, rerun the local gate, then push once. The merge janitor holds the PR as `conflicted`, and a re-stamp refuses it. |
| `no_review` | No `## Agent Review` comment exists for the current HEAD SHA yet | Wait for CI; push pending work only if you already have a genuine fix in hand. Do not pre-emptively guess findings. |
| `high_findings` | Latest review at HEAD has HIGH ≥ 1 (regardless of MEDIUM/LOW) | Fix the HIGH findings in-PR. Rule 1 of `CLAUDE.md` Agent PR Review. **With the canonical default `review.fix_mediums_with_high: true` (read from the BASE `.hstack.yaml`, hstack#4295) and MEDIUM ≥ 1 on the same head, also fix every MEDIUM in the SAME one batched push**: the HIGH fix restarts review anyway, so the MEDIUMs ride in it. The JSON output lists them as `mediums_to_fix` (same entries as `medium_citations`) with `deferral_route: false`: build NO `deferred-medium` tracker, NO cross-link and NO follow-up PR for this head. A PASS that carries a HIGH is not merge-ready. With the knob `false` the state is unchanged (HIGHs fixed in-PR; the MEDIUMs are handled by the next verdict, typically `medium_only_defer`). A MEDIUM-only verdict never reaches this state. `ultramerge` keeps its own HIGH deferral workflow below, unchanged. |
| `design_conflict` | Latest review at HEAD has `DESIGN_CONFLICT` ≥ 1 | Post `USER DECISION REQUIRED:` per Rule 11. Do NOT patch on your own authority. |
| `escalate_round_cap` | The verdict would route to one more fix round (`high_findings`, or `medium_only_fix_in_parent`; named in `routed_state`) and its review round (`review_round`) is past `review.round_cap` (default 5, read from the BASE `.hstack.yaml`, so a PR cannot raise its own cap; DECIDED on hstack#4783, part c, comment 7262759578). The COUNT backstop beside Step-Back's SHAPE signals: it fires from round 6 whatever the findings look like. A PASS still merges at any round, a `medium_only_defer` still defers and merges, and a `design_conflict` keeps its own escalation | **Escalate, do not push another fix.** Run `python3 scripts/own_pr_review_state.py <pr> --repo <owner/repo> --post-escalation`: it posts the `USER DECISION REQUIRED:` comment carrying the cycle table (round, head, HIGH, MEDIUM, first finding, from the recorded verdicts; `escalation_body` in `--json`) once per head, and reuses one already posted for this head (`escalation_posted`). Then STOP: deliver the question with `AskUserQuestion` in an interactive session. The pre-push hook refuses a push on this state, the merge janitor holds it, and both daemons read the comment as a pending decision. A top-level `DECIDED:` comment after it, written by the repository owner account or a login in the base `review.round_cap_operator_logins` (never a bot or a reviewer account), re-enables the normal route, and the cap then counts only the heads reviewed after that decision. |
| `test_only_high_defer` | HIGH ≥ 1, `DESIGN_CONFLICT` = 0, the base's `review.test_only_high` is on (off by default), and EVERY HIGH names only files that setting declares as tests; the PR is no deferral follow-up and would defer if those HIGHs were MEDIUMs. One HIGH in any other file, one that names no file, or an unreadable one keeps `high_findings` | **Defer exactly like `medium_only_defer`, and merge the parent.** The tooling files each such HIGH in the tracker as `- [HIGH] [path:line] …`; the guarded merge validates the same tracker and cross-link. When you file by hand, save the verdict to defer with `python3 scripts/review_test_high_fold.py verdict --repo <owner/repo> --pr <parent> > <verdict-file>`, never with `gh pr view`. The follow-up is due 24 h after the parent merges and is built before any other deferral. A HIGH in the follow-up itself is fixed in place |
| `medium_only_defer` | HIGH = 0, `DESIGN_CONFLICT` = 0, MEDIUM ≥ 1 (LOW alone opens NO deferral — operator ruling 2026-09-18; a LOW-only PASS is `clean_pass`), for a deferral's real-fix PR only while no follow-up safeguard refuses (at review rounds 1-2 its tracker carries an originals manifest, which needs `review.grades_originals: true`, and from review round 3 an unmanifested tracker, the default, no longer refuses on its own; every original a manifest names is graded and none is UNRESOLVED; deferral depth 1, or any known depth from review round 3: see "A follow-up defers NEW MEDIUMs, never the originals"), and `defer_round` < 3. Emitted under BOTH `review.medium_blocks_merge` policies. A REPEAT round (`prior_deferral_present=true`, or a cross-link that no longer names this head) RE-STAMPS the existing tracker instead of filing a second one — see "Round count" under the MEDIUM-Deferral Workflow | **Defer via a `deferred-medium` tracking issue + cross-link comment, then merge the parent — do NOT push another MEDIUM-only fix to the parent.** Under the strict default the cross-link is MANDATORY and is validated by `guarded-gh-pr-merge.sh` (deferred-medium label + `**Source SHA:**` matching THIS head — no owner/auto-fixer required), so a missing/stale/malformed cross-link blocks the parent. Under the advisory opt-out (`review.medium_blocks_merge: false`, hstack#1301) MEDIUM never blocks and the cross-link is optional bookkeeping. |
| `medium_only_fix_in_parent` | Same shape as `medium_only_defer`, reached two ways: `defer_round` ≥ 3 (this parent has already deferred three rounds), or, at ANY round including the first, a deferral's follow-up PR whose deferral a safeguard refuses, named in `followup_deferral_block` (for example a tracker with no originals manifest, which is every tracker under the default `review.grades_originals: false`; that one refuses only at review rounds 1-2, see `review_round`) | **Fix every outstanding MEDIUM in the parent in ONE batched push; no further deferral and no escalation.** Leave the existing tracker (named in the rationale) open and close it from the fix. The pre-push medium gate keys on `medium_only_defer`, so it does not block this in-parent push. See "Round count" under the MEDIUM-Deferral Workflow. |
| `medium_only_in_followup` | RETIRED (hstack#4702): no longer emitted. A deferral follow-up's MEDIUM-only verdict routes like a parent's (`medium_only_defer` / `medium_only_fix_in_parent`, with `followup_deferral_block` naming a refusing safeguard); see "A follow-up defers NEW MEDIUMs, never the originals". | An older classifier's output: fix in-PR. |
| `clean_pass` | HIGH = 0 and MEDIUM = 0, all required checks green, branch conflict-free. LOW findings MAY be present: they are advisory under either `review.medium_blocks_merge` policy and open no deferral (operator ruling 2026-09-18), so this state does NOT assert the head is finding-free — a LOW-only PASS lands here | Merge parent via `bash scripts/guarded-gh-pr-merge.sh <pr>`. **HStack sync propagation exception:** if the PR is a propagation from hstack (title starts `chore: hstack sync` / `Sync HStack`, OR it carries the `hstack-sync` label) AND the current Agent Review has a `### REDIRECT_TO_HSTACK` section, merge via `bash scripts/pr-finish-sync-redirect-merge.sh <pr>` instead — it files the canonical findings upstream as hstack issues and posts the audit comment the guarded-merge sync gate requires, then merges. See "HStack sync propagation merges" below. |

**Why this section exists.** The helper removes interpretation from review routing: it counts findings, reads the base-owned policy, and emits one mechanical action. A MEDIUM-only verdict is `medium_only_defer` — defer it and merge the parent, never grind MEDIUMs in-parent — until the parent has deferred three rounds (`defer_round` ≥ 3), when it becomes `medium_only_fix_in_parent` and the MEDIUMs are fixed in the parent in one batched push. `review.medium_blocks_merge` does not change that route — it decides only whether the cross-link is gate-enforced (strict default) or optional bookkeeping (advisory opt-out). The classifier previously returned a `medium_findings` state under strict; that state is REMOVED because it contradicted the merge gate, which exempts a VALIDATED medium-only deferral under strict — no automation ever produced the cross-link the gate waits for.

## Conflict & Stale-Base Discipline (CRITICAL)

A failing PR review forces a re-push, which kicks off a new CI cycle. While that cycle runs, OTHER PRs may merge to `main` and silently invalidate the base of YOUR PR. The default symptoms are subtle: CI re-runs cleanly on the stale base, the agent-review job re-runs cleanly, but the GitHub merge button is greyed out because `mergeStateStatus=DIRTY`. Many ownership loops have wasted entire review cycles by pushing fixes onto a stale base, only to discover at "ready to merge" time that the branch needed a merge or rebase anyway.

**Mandatory before each push (and after every wake-up that re-enters the loop) — also called Step 0 in the operating contract:**

1. Resolve the PR's actual base branch fresh at the top of every wake-up:
   `pr_base="$(gh pr view <pr> --repo <owner/repo> --json baseRefName --jq .baseRefName)"`.
   Do NOT cache a startup-time base value across wake-ups — the PR can be
   retargeted while the loop is iterating.
2. Check the live PR state:
   ```bash
   gh pr view <pr> --repo <owner/repo> --json mergeable,mergeStateStatus --jq '"mergeable=\(.mergeable) state=\(.mergeStateStatus)"'
   ```
   If `mergeable` is `CONFLICTING` or `mergeStateStatus` is `DIRTY`, treat the branch as stale (a REAL conflict). Plain `BEHIND` is NOT stale: fleet repos have no required-up-to-date branch protection, so a BEHIND branch merges fine as-is — proceed to merge without touching the base, and run the base-merge below ONLY when a real conflict exists or the PR genuinely needs a fix that landed on the base. Do NOT trigger on `BLOCKED` — that's the GitHub signal for missing approvals / pending protected checks, not staleness.
3. **Resolve before the push.** Re-query the live PR base IMMEDIATELY before the
   merge — caching the step-1 `pr_base` value is unsafe because the PR can be
   retargeted between the initial check and the actual merge:
   `pr_base="$(gh pr view <pr> --repo <owner/repo> --json baseRefName --jq .baseRefName)" && git fetch origin "$pr_base" && git merge "origin/$pr_base" --no-edit`.
   Then resolve any conflicts (preserve BOTH sides per the PR Iteration Discipline
   rule in `CLAUDE.md` — never silently revert hunks that were already approved on
   either branch). `CHANGELOG.md` conflicts should be rare now that the project uses
   `changelog.d/` per-PR fragment files (each PR carries its own file, no shared edit
   point); when one DOES occur on a transitional / mixed-mode PR, keep ALL
   `Unreleased` entries from both branches.
4. After the merge, run only the static gates on the touched files (`ruff`, `mypy`, `shellcheck`, size caps): the merge can introduce its own issues. The tests run in the PR CI.
5. Push only after the merge commit + static gates are both clean.

**When to revisit:** every time you wake up to address review/CI feedback, run step 1+2 first. If the previous round's review took >5 minutes, the base has likely moved. Reviewer cycles, daemon wake-ups, user-paste cycles all qualify — assume the base moved.

**Why this matters:** review FAIL forces a fix-and-push loop. Each loop is a full CI + review cycle (~10 min). Pushing a fix onto a stale base wastes a full cycle when the merge has to happen anyway, AND risks silent regressions if the new main commits touch the same files. Always fetch + merge BEFORE pushing the fix. Don't make the user remind you.

## MEDIUM-Deferral Workflow (BOTH policies defer MEDIUM — strict-default requires a VALIDATED deferral, never an in-parent fix; advisory opt-out makes it optional)

**Route on the base policy.** Under BOTH policies a MEDIUM-only verdict is deferred, not ground out in the parent. The strict default only makes the deferral MANDATORY and gate-validated (the cross-link must exist, be well-formed, and name THIS head); the explicit `review.medium_blocks_merge: false` opt-out makes MEDIUM tracking optional, non-blocking bookkeeping. LOW remains informational under either policy.

**Under the advisory opt-out only** (`review.medium_blocks_merge: false` in the base `.hstack.yaml`), when agent-review (OR your own pre-push self-review) reports HIGH=0 with at least one MEDIUM or LOW finding — **regardless of the PASS/FAIL verdict label** — you may **MERGE THE PARENT IMMEDIATELY**: with the advisory knob only HIGH and `DESIGN_CONFLICT` findings block the parent; MEDIUM/LOW never do, and require **no** deferral to merge. **Under the strict default (`review.medium_blocks_merge: true`) an open MEDIUM does block the merge — but the sanctioned answer is the VALIDATED deferral (deferred-medium tracking issue + cross-link comment naming THIS head), not an in-parent fix round; never merge a strict-base parent whose MEDIUM is neither fixed nor validly deferred.** What stays forbidden under the advisory opt-out is the reverse — **pushing MEDIUM "fixes" into the parent** to flip the verdict to PASS (each in-parent round burns ~10 min CI+review on cosmetic refinement when the parent is otherwise ready). Optionally file a `deferred-medium` tracking issue for MEDIUMs worth remembering; that is fire-and-forget, and the parent ships now. (LOW-only deferrals are bookkeeping — LOWs alone never block merge under either policy — but record them in the same follow-up so the audit trail stays complete.)

The ONLY exception: when the MEDIUMs collectively meet the bar of a HIGH (the reviewer fragmented one underlying defect into multiple MEDIUMs, or a MEDIUM describes user-visible breakage that was mis-graded). Treat that as a `USER DECISION REQUIRED:` escalation per the Escalation Contract — do NOT keep pushing fixes in the parent on your own authority.

Pre-push self-review note: the codex executor's own pre-push review of a candidate commit follows the same rule (the Claude executor has no pre-push self-review — it relies on the official `Agent PR Review` cycle alone). If your self-review surfaces only MEDIUMs on the commit you're about to push, push it as-is — let CI + Agent PR Review run on it, and route any MEDIUMs the official review confirms through this workflow. Do NOT iterate the candidate commit internally to clean MEDIUMs before pushing; that's the whack-a-mole this rule was created to stop (QTP #1636 burned 22 commits + multiple CI cycles this way before the rule flipped from "MAY defer" to "MUST defer").

**Issue-based deferral (A1b).** A deferral files a **`deferred-medium` tracking ISSUE** capturing the findings — NOT a stub follow-up PR. The old "open a follow-up PR carrying a `.followups.d/` marker that restates the findings" pattern is retired: a follow-up must LAND the fix, not restate it, and the merge-gate stub guard (`pr-merge-preflight.sh` / `guarded-gh-pr-merge.sh` exit 10) refuses any follow-up whose diff is bookkeeping-only. The flow is: **defer → `deferred-medium` tracking issue → resolved by a normal follow-up PR at the owner's discretion that closes the issue.** Medium-defer is codex-free (2026-07-21): the `deferred-medium` label does NOT trigger any auto-fixer (that is the separate, manually-labelled `codex:fix` feature) — the OPEN `deferred-medium` issue is the whole durable artifact and you land the fix yourself.

**Where the deferred finding lives — own-code vs main-resident (hstack#1141).** Classify each deferred MEDIUM against the parent's net diff (`git diff origin/main...HEAD`): a finding is **parent-own-code** when its cited `file:line` is inside a hunk this parent adds/modifies (the code is **not yet on `main`**), else **main-resident**. `own_pr_review_state.py --json` exposes the MEDIUM `file:line` citations to do this mechanically.

- **Main-resident** (cited code already on `origin/main`): the standard A1b below, unchanged — the `deferred-medium` real-fix PR is cut off `main`, which already has the code.
- **Parent-own-code** (cited code only in this PR): **still use the SAME issue-based deferral — do NOT branch off the parent head by default, and do NOT resurrect the retired "open a follow-up off `main` with the fix committed BEFORE merging the parent" form** (it is circular: `main` has no such code yet). A1b's ordering resolves the circularity: **defer → MERGE THE PARENT FIRST (the code lands on `main`) → THEN the real-fix PR is authored off the post-merge `main`** (which now has the code). Medium-defer is codex-free (there is no auto-fixer): the `deferred-medium` label is only the merge-gate tracking marker, so nothing runs at creation and nothing needs re-triggering. **After the parent merges**, author the real fix yourself off the now-complete `main` (step 6), or let the next own-pr session land it. The `Finding scope: parent-own-code` body line is a human-readable note recording WHY the fix waits for the post-merge `main`.
- **Exception — off-parent-head follow-up + rebase (only when the fix PR must exist BEFORE the parent merges**, e.g. a reviewer wants the fix in hand, or a stacked dependency): (a) **in an EXTERNAL worktree — NEVER run `git checkout -b`/`switch` from `$HSTACK_REPO`, a Dropbox-synced shared checkout where a branch switch corrupts every other agent's working copy (Dropbox-Safety Rule)**: claim a slot with `scripts/worktree-claim.sh claim hstack`, or `git -C "$HSTACK_REPO" fetch origin <parent-head-branch>` then `git worktree add ~/ClaudeWorktrees/HStack/<slot> -b <owner>/fix-issue-<issue>-<slug> origin/<parent-head-branch>`; `cd` into that worktree and open the PR **ready-for-review with `--base <parent-head-branch>`** (its diff is fix-only); (b) merge the parent (`pr-finish-deferred-merge.sh <parent>`); (c) from inside the worktree `git fetch origin main && git rebase origin/main && git push --force-with-lease`, then `bash scripts/pr-retarget-stacked-children.sh` (or `gh pr edit <fu> --base main`) so the follow-up's base is `main` and GitHub does not auto-close it when the parent's head is deleted; (d) the force-push advances the head SHA, which **re-triggers CI incl. agent-review automatically**. If CI must be retried on an unchanged head, rerun ONLY the exact existing job (`gh run rerun --job <job-database-id>`) — including Agent Review; never `--failed`, and never a whole-workflow rerun or dispatch to manufacture a replacement event (generic dispatch does not recreate pull-request event context or check identity). A genuinely runless head **fails closed**: escalate with the PR/head/workflow evidence. **Never push an empty commit and never close/reopen the PR to manufacture an event.** Then own it to PASS. This is the EXCEPTION, not a second model; the A1b merge-first path is the default.

**Round count, not the binary HIGH=0 (hstack#1141; re-decided by the operator ruling of 2026-09-08).** Gate on round count, NOT on HIGH=0 — but the round count now selects between THREE self-service actions, and **none of them is an escalation**. A FIRST-round `medium_only_defer` (`own_pr_review_state.py --json` → `prior_deferral_present=false`) is a **clean single-round deferral** — take the designed path (file issue, merge, done). A **REPEAT** round (`prior_deferral_present=true` / `defer_round` 1 or 2) stays `medium_only_defer` and **RE-STAMPS** the tracker the first round opened: move its `**Source SHA:**` to this head, APPEND this round's findings under a `## Round <k> — <head-sha>` section, post a fresh `MEDIUMs deferred to issue #N` cross-link carrying THIS head, then merge. `--json` hands you the tracker to re-stamp in `prior_deferral_issues` (oldest first; the LAST entry is the live one), and the bare-CLI rationale names it too — including a tracker cited only by a cross-link that carries no parseable `**Source SHA:**`. **Every repeat round goes through ONE command:** `python3 scripts/deferral_restamp.py --pr <parent> --head <head-sha> --repo <owner/repo>` (add `--issue <N>` when you already hold the tracker number, e.g. from the idempotency gate below). It refuses before any write unless this head's verdict is a medium-only deferral with rounds left and the tracker is OPEN and `deferred-medium`-labelled, then moves the `**Source SHA:**` stamp, appends the `## Round <k>` section, APPENDS round <k> to the tracker's originals manifest when the tracker carries one and the base sets `review.grades_originals: true` (so a follow-up's review grades this round's findings too; with the knob off a manifest tracker refuses, exit 1), and posts the cross-link; it prints the tracker number. Exit 3 means the tracker is unusable: file a fresh one through the idempotency gate below; exit 4 means the rounds are spent: fix in the parent; exit 5 means `--head` is not the current head: re-read it; exit 6 means this verdict is not a medium-only deferral. Never re-stamp with `gh issue edit` by hand, never append only Markdown, and never hand-edit the manifest block: a hand re-stamp keeps the earlier rounds' manifest byte for byte, so the follow-up would grade only round 1 while the tracker lists both (round 6 of #4704). Do NOT file a second tracker, and do NOT escalate. At `defer_round >= 3` the state becomes **`medium_only_fix_in_parent`**: three deferral rounds on one parent — fix the MEDIUMs in the parent in ONE batched push; no further deferral, no escalation. (Because that is its own state, the pre-push medium gate — which keys on `medium_only_defer` — stops blocking the in-parent fix by construction; no unlock comment is needed.) A follow-up's ORIGINALS graded UNRESOLVED round after round is a DIFFERENT shape: they are never re-deferred (hstack#4702), so fix in-PR or escalate. The retired instruction, recorded so a reader of an older transcript can place it: "STOP and escalate via `USER DECISION REQUIRED:` with a cycle table rather than deferring again" — the operator is no longer in this loop.

**Stale deferral, not a repeat one (hstack#1573).** `prior_deferral_present` and `deferral_stale` are different signals and must not be confused. `prior_deferral_present=true` says an EARLIER round also deferred; `deferral_stale=true` says **the LATEST cross-link on this PR does not name the current head**. Whether that REFUSES the merge is the separate `deferral_stale_blocks_merge` field, which mirrors the gate's own guard exactly (strict `review.medium_blocks_merge`, MEDIUM>0, HIGH=0, DESIGN_CONFLICT=0); when it is true the gate refuses — correctly, silently, and forever. Under an advisory base policy, or with MEDIUM=0, or with a HIGH outstanding, the gate never inspects the cross-link, so a stale one costs nothing and there is nothing to re-stamp. Latest ELIGIBLE, not "none of them": the gate selects the newest cross-link posted at or after the current head's review findings were published and validates only that one. So a current cross-link followed by a stale one is still refused — and a cross-link naming the current head but written BEFORE that review is refused too, since the gate never considers it. Nothing about its SHA is wrong in that case, only the ordering; re-post it. The signal does not reproduce the gate's exact publication anchor (which is edit-aware, from timestamps `gh pr view --json comments` does not export); it uses the EARLIEST review at this head, a provable lower bound, so its eligible set is always a superset of the gate's. That is what keeps the signal safe in the direction below — it can miss a stale deferral, never invent one. The blocking signal is one-directional — `deferral_stale_blocks_merge=true` PROVES the gate refuses; false means "not provably stale", not "will merge" (that question belongs to the merge gate itself; a read-only `guarded-gh-pr-merge.sh --check-only` is proposed in hstack#1588 and is NOT yet available — do not invoke it until that lands). Any push after the deferral was built causes it, and a MEDIUM-only PR that needs a `main` merge to resolve a conflict hits it every time. A PR can carry a prior-round cross-link AND a current one; when the current one is the later of the two that is a repeat deferral and NOT stale. On `medium_only_defer` with `deferral_stale_blocks_merge=true`: **re-stamp before merging** with the same `python3 scripts/deferral_restamp.py --pr <parent> --head <head-sha> --repo <owner/repo>` command (it moves the `**Source SHA:**` to the current head, appends this head's findings as a new round in the body AND in the originals manifest, and posts the fresh cross-link carrying that head); never refresh the tracker body by hand. **First check `deferred_findings_changed`, and read it together with `deferred_findings_comparable`.** When `changed` is `false` AND `comparable` is `true`, re-stamp: the findings did not oscillate, the pointer went stale, so do NOT treat it as a whack-a-mole repeat and do NOT escalate. When `comparable` is `false` the cross-link carries no parseable finding, so whether they moved could NOT be determined: re-stamping is still the fallback — an unreadable artifact is not evidence of a repeat deferral — but read the tracker body BY HAND before merging, because `changed=false` here means "could not tell", not "verified unchanged". When it is `true` the LATEST cross-link deferred DIFFERENT findings than this head carries — a push produced new findings before the new cross-link was posted — so this is a repeat deferral wearing a stale pointer's clothes. Since the 2026-09-08 ruling that ALSO re-stamps, and the objection that used to block it (re-stamping would discharge the brake on findings nobody deferred) is answered by the APPEND: this round's findings go under their own `## Round` heading and the previous round's stay in place, so nothing is discharged silently. The rationale names WHICH findings moved so you can check it. Identity is citation PLUS description, so two different findings at the same `file:line` are correctly seen as different. Measured in lose-it 2026-07-30: three of four open `medium_only_defer` PRs were in this state, and one merged within seconds of a manual re-stamp.

**A RED deferral head: WHERE the red lives decides the push (hstack#1683).** Every `medium_only_defer` instruction ends in a merge, and the tests-green gate refuses a head whose checks are red whatever the deferral says. `own_pr_review_state.py --json` reads the head's checks through the same `tests_green_predicate.py` the merge gate loads and reports `ci_tests_green` (`red` / `not_red` / `pending` / `absent` / `unknown`), the `ci_failing_rows`, and `ci_red_action`. Under an ACTIVE focus window on a PR into `main` it applies the same waive-FAILED lanes `focus-aware-merge.sh` hands the gate (hstack#1919), and `ci_focus_waiver` says which were applied or why none were. It applies the BASE `merge_gate` knobs first, through the gate's own `merge_gate_knobs.py` (hstack#2126): a row matching `merge_gate.advisory_check_patterns` is never counted as red and is only listed in `ci_advisory_rows` — a red advisory row (e.g. `pytest (full suite)`) is NEVER a reason to push or rerun this head — while a `merge_gate.never_waived_checks` row (e.g. `quality`) is offered to no waiver, the focus one included. Unreadable knobs read `unknown`, because the gate refuses the merge on them: the rationale names the cause, and the bare CLI exits 3 (`--json` keeps exit 0 and carries it as `ci_probe_error`). `ci_red_action` which is null unless the head is red. On a red head it is `classify_ci_red_cause` until you supply the cause, because the cause is evidence only you can gather: classify the failing rows with `own-pr-ci-failed.md` Step 2 (the scope-overlap check, plus the base branch's own CI), then re-run the classifier with `--ci-red-cause <cause>` and do exactly the one action it names:

| `--ci-red-cause` | Where the red lives | `ci_red_action` | The push |
|---|---|---|---|
| `branch` | this PR's diff broke it (Bucket A) | `push_branch_fix_only` | ONLY the fix for the refusing rows. Do NOT fold the deferred MEDIUM fix in; the pre-push CI-RED-CAUSE exception (hstack#1945) is the one case where you may, and only when that MEDIUM IS the red. |
| `main_fixed` | inherited from the base, which has since been repaired (Bucket B) | `merge_base_only` | ONLY `git merge origin/<base>`, with no fix and no MEDIUM in it. This is the CLAUDE.md case of a PR that "genuinely needs a fix that landed on main". |
| `main_broken` | inherited from a base that is STILL red (Bucket D Step D.0) | `wait_for_base_fix` | NOTHING. No push to this parent can repair it; the repair is a separate PR against the base. Once the base carries it, re-run with `main_fixed`. |
| `flake` | infrastructure (Bucket C) | `rerun_exact_job` | NOTHING. Rerun only the exact failed job; the head does not move, so its review and its deferral stay valid. |

A push (`branch`, `main_fixed`) voids this head's review and the deferral's `**Source SHA:**`. The deferral is not lost: once the new head is reviewed, the classifier reports `deferral_stale_blocks_merge=true` and the re-stamp path above moves the tracker and cross-link to that head. Folding the MEDIUM fix into a push "because a push is owed anyway" is the shortcut this table exists to stop: the push is owed to the red, not to the MEDIUM, and a MEDIUM fixed in the parent starts another review round, whose new findings sit in the code that round just touched.

**Tracking-issue idempotency gate.** NEVER file a duplicate tracking issue. The canonical key is parent PR + exact issue title, not branch name and not head SHA. Before creating, acquire or validate the parent PR writer lease from the Operating Contract. Under that parent claim, write the tracker body (step 1 says what it must contain) to a file, save the parent's current-head verdict to another (`gh pr view <parent> --repo <owner/repo> --json comments --jq '[.comments[] | select(.body | startswith("## Agent Review") and contains("**SHA:** `<head-sha>`"))] | last | .body' > <verdict-file>`), and run the shared lookup-or-create helper: `PYTHONPATH=scripts python3 -m codex_own_pr.deferral_tracker_key --repo <owner/repo> --title "<issue-title>" --body-file <file> --verdict-file <verdict-file> --base-ref "$(gh pr view <parent> --repo <owner/repo> --json baseRefName --jq .baseRefName)"` where `<issue-title>` is exactly `Deferred MEDIUM findings from #<parent>`, `Deferred HIGH findings from #<parent>`, or `Deferred findings from #<parent>`. `--verdict-file` makes the helper refuse (exit 1, nothing looked up or filed) a body that lacks any MEDIUM finding line of that verdict exactly as printed, naming each missing line: the merge gate needs every record verbatim, so copy the lines out of the saved verdict file, never retype them (its double-backtick code spans are part of the record; hstack#3468). It reads MEDIUM lines only, so omit it for a HIGH-only deferral. With `--verdict-file`, and only when the base branch's `.hstack.yaml` sets `review.grades_originals: true` (an EXPLICIT reviewer capability, default `false`, read from `--base-ref`, REQUIRED with `--verdict-file` and always the parent PR's actual `baseRefName`, the same base `deferral_restamp.py` reads, so a stacked PR files and re-stamps under ONE policy; set it only where the rendered canonical `agent-review.sh` grades originals, never infer it from a verdict), the helper also writes the **originals manifest** into the body it files (hstack#4702): an HTML comment `<!-- hstack-deferral-originals v1 ... -->` holding one JSON entry (`id` `1.<n>`, `file`, `line`, `text`) per MEDIUM row of that verdict. A follow-up's review grades exactly those entries, never the body's Markdown; a repeat round's `deferral_restamp.py` APPENDS its round, and nothing renumbers. Never write, retype or edit the block by hand: a reused tracker gains its round only through `deferral_restamp.py`. A tracker without it (filed before it existed, or by a path that does not write it) has no gradeable originals, so its follow-up fixes its MEDIUMs in place. It is the SAME function the post-merge watchdog files through, so whichever of the two runs second reuses the first one's tracker instead of filing a twin beside it (hstack#1691). It searches every issue state for the exact title (`--state all --search "\"<issue-title>\" in:title"`) and prints `{"number": N, "created": true|false}`. `created: false` means an exact-title match is **`OPEN`** and was reused — FIRST re-stamp it with `python3 scripts/deferral_restamp.py --pr <parent> --head <head-sha> --repo <owner/repo>` `--issue <N>` (the repeat-round command above: it appends this round to the body and to its originals manifest and posts the cross-link), never by editing its body by hand (there is no auto-fixer to re-trigger; the re-stamped OPEN issue is the durable artifact on its own). If the only exact-title matches are **`CLOSED`** (a resolved tracker — a prior follow-up already landed the fix and closed it), the helper does NOT reuse it: it files a **FRESH** issue from your body file (`created: true`) and leaves the closed one as audit history. A non-zero exit is a refusal (an unreadable or saturated search) and names the repo and title — never fall back to a bare `gh issue create`. If the parent lease is held by another handler, stop this deferral attempt and do not file an issue. If the lease helper is unavailable, the title search remains a hard gate before create; document that weaker atomicity in the escalation note, but never create without the title search.

**The filing claim's owner (hstack#6745).** The duplicate check `python3 scripts/check_deferral_duplicate.py --pr <parent> --head <sha>` takes a local filing claim before it answers. Under an agent runtime, never key that claim on `--owner-pid "$$"` alone: each shell-tool command runs in a fresh shell, so `$$` dies with the command (or names an unrelated process), and a claim keyed on it reads free at once or OWNED forever. The claim's owner token defaults to the agent session id from the environment (`CLAUDE_CODE_SESSION_ID`, `CODEX_SESSION_ID`; `--owner-token <id>` overrides it), and the claim stays live while its owner refreshes it with `python3 scripts/check_deferral_duplicate.py --pr <parent> --head <sha> --heartbeat --claim-token <token>` inside the heartbeat TTL (`review.deferral_claim_heartbeat_ttl_minutes` in the base `.hstack.yaml`, default 30); a claim whose heartbeat expired is free. `--owner-pid` is for a long-lived plain shell only, and it must be the command itself or one of its ancestors: any other pid is refused at claim time. Release the claim with `--release --claim-token <token>` once the tracker exists.

Do ALL of the following IN ORDER, BEFORE merging the parent:

1. **File the `deferred-medium` tracking issue through the idempotency gate above** — the helper both looks up and creates. On create it **first provisions the label** (a consumer provisioned under the old contract has only `codex:fix`, so a first deferral would fail at create), tolerating ONLY the benign "already exists" and surfacing any real (auth/permission/network) failure, then files `Deferred MEDIUM findings from #<parent-pr>` WITH `--label deferred-medium`; a reused OPEN tracker that lacks the label gets it added. The body MUST contain the source review SHA (`**Source SHA:** \`<sha>\``), every deferred MEDIUM with its `file:line` citation copied verbatim from the parent's review comment, and a link back to the parent PR. **Always create WITH `--label deferred-medium`** — the merge gate (`guarded-gh-pr-merge.sh`) refuses a cross-link to a tracker that lacks the label, so a label-less tracker would deadlock the parent merge (hstack#1145). **For a parent-own-code deferral** (cited `file:line` inside `git diff origin/main...HEAD`), ALSO add a body line `Finding scope: parent-own-code` as a human-readable scope note — the real fix is produced after the parent merges (step 6), off post-merge `main`. **Why `deferred-medium`:** the merge gate refuses a cross-link to a tracker lacking the label, so the label is the gate's tracking marker. You resolve the finding with a normal follow-up PR at your discretion (no auto-fixer runs). **Why an issue, not a stub PR:** a follow-up PR exists to LAND the fix; the merge-gate stub guard (exit 10) refuses a follow-up whose diff merely restates the findings, so a stub follow-up cannot merge anyway.
2. **Cross-link on the parent.** Top-level comment on the parent PR with the literal first line `MEDIUMs deferred to issue #<N>` (note `issue`) and the same `file:line` citations. Keep the `**Source SHA:** \`<sha>\`` line and the `## Source MEDIUM findings` block. The audit trail must be searchable from either direction.
3. **Start the follow-up builder in this same turn.** The deferred finding is resolved by a normal follow-up PR off post-merge `main`, and the turn that files or re-stamps the tracker and merges the parent also starts that PR's builder. If delegating, start the builder now and tell it to wait for the parent merge in step 5 before cutting the follow-up from `main` (subject to the off-parent-head exception in step 6). If building it yourself, do steps 4 and 5 first and start the follow-up as your own next task immediately after the merge, in this turn (see "The turn that defers starts the builder" below); do not hold the parent merge for the follow-up. The follow-up is closing the tracking issue. There is no auto-fixer to watch; the OPEN issue is the durable record until then.
4. **Retarget any stacked-child PRs FIRST.** Before the final guarded merge on the parent, run `bash scripts/pr-retarget-stacked-children.sh <parent-pr>`. This finds every OPEN PR whose base branch is the parent's head branch and retargets each to the parent's base (typically `main`). If the repo has GitHub's "auto-delete head branch after merge" enabled (the default for most consumer repos), merging the parent deletes its head branch a few seconds after merge — and GitHub AUTO-CLOSES every open PR that was targeting it. Retarget is metadata-only (no commits touched); safe to run idempotently. Origin: QTP #2301 auto-closed 3 s after #2300 merged 2026-05-20. `pr-finish-deferred-merge.sh` invokes this script automatically; manual guarded-merge callers MUST run it explicitly.
5. **Merge the parent.** All HIGH findings resolved, CI green, branch conflict-free, stacked children retargeted. Use `bash scripts/pr-finish-deferred-merge.sh <parent-pr>` (which verifies the cross-linked tracking issue exists, retargets children, preflights, and merges in one shot) OR `bash scripts/guarded-gh-pr-merge.sh <parent-pr>`. **A deferred-MEDIUM parent is READY: merge it in the same session that builds the second artifact.** Deferring is not the end state; the merge is. The moment both artifacts exist and name the current head and the gate's checks are green on it, run the merge; no other wait is owed (under `fast_platform` the gate is Agent Review, `quality` and managed drift only). **Leaving a deferred-MEDIUM PR open is a defect, not a safe pause:** `main` advances, any later push voids the verdict and the whole deferral is rebuilt against a new head, and every retrigger re-burns runner slots. **Sweep, don't wait to be asked:** when wrapping up PR work, run `python3 scripts/own_pr_review_state.py <pr> --json` across the open PRs and merge every eligible `medium_only_defer` (both artifacts present for the current head) and `clean_pass` head, oldest first; where `scripts/merge_ready_sweep.py` ships, `--show [--pr N]` prints the merge janitor's decision and reason for each open PR, so read it before assuming a green PR was forgotten.
6. **Land the fix as a follow-up PR (no auto-fixer).** Medium-defer is codex-free — nothing auto-produces the fix. The builder started in step 3 authors the follow-up PR off post-merge `main` that LANDS the deferred fix and closes the tracking issue. **The follow-up PR MUST be recognizable as a follow-up so it is never itself routed into `medium_only_defer` (the recursive chain this section forbids):** give it a title starting `Fix #<issue>:` **AND/OR** a branch matching `fix-issue-<issue>-*` — `own_pr_review_state.classify` keys on exactly those two shapes. Put `Fixes #<issue>` in the body too so GitHub auto-closes the tracker on merge. For a **parent-own-code** deferral the cited code only exists on `main` after the parent merged, so the follow-up is cut from post-merge `main`. If the **off-parent-head exception** was taken (the follow-up was opened before the parent merged), FIRST complete its rebase-onto-`main` + CI-retrigger step (see the own-code-vs-main-resident subsection above), THEN own it through the normal loop. The OPEN `deferred-medium` issue is the durable record until the follow-up lands. Either way: no recursive deferral.

**The turn that defers starts the builder, and the turn that merges a fix finishes its bookkeeping.**
- **The turn that defers also starts the follow-up builder.** The session that files or re-stamps a tracker and merges the parent starts, in that same turn, the builder of the tracker's follow-up (an agent, or its own next task); filing the tracker is not the end of the turn. A tracker with no builder is debt nobody is working: measured at the reference consumer on 2026-11-21, 10 of 16 open trackers were over 24 h old and only 2 had a fix PR. A MEDIUM that truly cannot be worked now still gets its builder, which may conclude "not a defect" and argue it as below.
- **A fix that cannot carry `Fixes #<issue>` closes its issue in the turn it merges.** When the fix PR cannot carry the keyword (the issue is not a tracker, the fix landed in a PR not titled as a follow-up, the resolution is "verified stale"), the session that merges it closes the issue with its evidence comment (merged PR, merge SHA, re-measured reading), or opens the issue-disposition PR when the claim is contestable, **in the same turn as that merge**, never at a later check-in. Why: measured at the reference consumer over 30 days (n=96), the ledger PR itself merged in a median 0.11 h, but the lag from the first merged PR naming the issue to its close was a median 13.4 h (p90 130.5 h), all of it the owner not yet writing the row.

**The guard ENFORCES this sequence — its block is BY DESIGN, not a contradiction.** `guarded-gh-pr-merge.sh` (and `pr-finish-deferred-merge.sh`) REFUSE to merge a MEDIUM-only FAIL until step 2's `MEDIUMs deferred to issue #<N>` cross-link comment exists (it also still accepts the legacy `MEDIUMs deferred to #<followup>` PR form for in-flight defers) — it reports `Agent Review … has MEDIUM=<n> unaddressed and no 'MEDIUMs deferred to issue #<issue>' cross-link comment found`. That refusal IS this workflow being enforced; step 2's comment is exactly what unlocks the guarded merge. So at a MEDIUM-only FAIL the guard correctly blocks an *un-deferred* merge — do NOT misread that block as any of: "the guard won't merge, so I'll keep fixing MEDIUMs in the parent" (the cycling pattern above); "…so I'll merge with bare `gh pr merge`/`--admin`" (bypassing the gate — forbidden by the PreToolUse hook + the `gh` exec-wrapper, and it strips the audit trail); or "…so I'll ask the operator how/whether they want this merged" (the rule has already decided — a MEDIUM-only verdict is never an operator question; asking burns operator attention on a settled decision and is the exact regression of hstack#1134 / QTP #2877). Complete steps 1–2 and the same guarded merge goes through. There is no MEDIUM-only FAIL state in which plain `gh pr merge` is the sanctioned path; the guard is always the merge mechanic.

**If the tracked finding turns out to be a non-defect, ARGUE it — do not close the issue on your own judgement and do not merge an argument as the fix.** Agents MAY close issues (operator ruling 2026-09-11, hstack#1875; only reopen is refused), but a contestable claim needs review first, so an agent that concludes a tracking issue is closable (already fixed on `main`, obsolete, a non-defect, a duplicate) opens a separate **doc-only issue-disposition PR**: one record at `docs/dispositions/<issue-number>-<slug>.md` carrying the issue link, the explicit claim, re-runnable evidence (merged commit SHAs and the hunk, `file:line` excerpts, named tests with observed results), and what would falsify the claim. Agent PR Review judges the argument; PASS means it survived review and the issue may be closed, citing the merged disposition; FAIL means the issue stays open and the fix is real work. The disposition NEVER rides inside the follow-up PR: the stub guard counts a `docs/dispositions/` path as bookkeeping inside a `Follow-up … from #<parent>` PR (exit 10), because an argument is not a fix. Full rule and record skeleton: `docs/engineering-standards.md` "Issue-disposition PRs".

**A follow-up defers NEW MEDIUMs, never the originals (hstack#4702, OPERATOR RULING 2026-11-23).** A follow-up PR — one that lands a deferral's fix (`Fixes #<tracker>`, a `Fix #<issue>:` title or a `fix-issue-<issue>-*` branch, each counted only when its issue is a deferral tracker, or a legacy `Follow-up MEDIUMs from #` PR) — follows the SAME deferral workflow as any parent: at deferral rounds 1-2 a MEDIUM-only verdict files a new `deferred-medium` tracker plus the `MEDIUMs deferred to issue #<M>` cross-link and merges through `guarded-gh-pr-merge.sh`; from round 3 the MEDIUMs are fixed in the PR in one push. Three safeguards govern the chain: (1) Agent Review is given the tracker's originals, from its originals manifest (above), and grades each one RESOLVED or UNRESOLVED against the code at the PR head (not the diff: a ledger PR closing a tracker whose fix already merged grades RESOLVED) in the verdict's `### Deferred originals` section. A third grade, `DISMISSED`, closes an original the repository owner accepted as NOT WORTH FIXING (founders' decision, 2026-12-17, DECIDED at https://github.com/hadrien-de-march/hstack/pull/6650#issuecomment-7805106824): it stands only when the PR body carries exactly one `Dismissal acceptance: <URL>` line naming an unedited comment that starts `DECIDED:`, by the repository owner, naming that original with a reason, AND the diff adds `- NOT WORTH FIXING <original id>: <reason>` to a Markdown ledger. The review runner checks both (`_deferral_original_dismissal.py`) and grades any other `DISMISSED` as UNRESOLVED (a HIGH); the classifier counts a `- DISMISSED [<id>]` row as graded, never unresolved, while the body carries the acceptance line; the verdict records the acceptance it graded (`Dismissal acceptance reviewed: <URL> sha256 <fingerprint>`), and the merge gate (`followup_deferral_gate.py`) and the Medium Defer Watchdog re-check both live, the comment still hashing to that fingerprint, before a merge or a tick of a section whose originals are all RESOLVED or DISMISSED, and that done line ends `(dismissed: <n>)`. The tracker writers record that manifest only where the base `.hstack.yaml` sets `review.grades_originals: true`; under the default `false` the tracker has none, so its follow-up fixes its MEDIUMs in place at review rounds 1-2 (`followup_deferral_block: tracker_unmanifested`); from review round 3 (`review_round` in the `--json`, counted like Agent Review's own: 1 + the distinct earlier heads with a verdict, an INFRASTRUCTURE one included; a trusted verdict that does not read makes it `null` with `review_round_unprovable` naming the comment, as Agent Review reads that round `unknown`, and where the round decides the route the follow-up fixes in place, `followup_deferral_block: round_unknown`; DECIDED on hstack#4891 after #4887 took 12 MEDIUM-only rounds) the unmanifested tracker alone no longer refuses, and the follow-up defers its NEW MEDIUMs like a parent (`medium_only_defer` with `followup_unmanifested_bound: true`) while every other safeguard still applies; the tracker it files follows `review.grades_originals` as usual, and that tracker's own follow-up, at depth 2, takes the same round bound (safeguard 2); any verdict, a clean PASS included, authorizes the merge only while the trackers still hash to the inventory it graded — an UNRESOLVED original is a HIGH (fix it here), and a verdict that leaves an original of a manifest tracker ungraded cannot defer, at any round (an unmanifested tracker has no original to grade); (2) at deferral depth 2 or more (a follow-up of a follow-up) the PR fixes in place at review rounds 1-2 (`followup_deferral_block: depth_limit`); from review round 3, counted as above, a MEDIUM-only verdict defers like any follow-up's (`medium_only_defer` with `followup_depth_bound: true`) while every other safeguard still applies (OPERATOR RULING 2026-11-26, "Why not [...] medium deferral", DECIDED on hstack#4959, comment 7185702906, after #4959 took nine review rounds at depth 2); a depth that cannot be established (`depth_unknown`) still fixes in place at every round, and a HIGH or a `DESIGN_CONFLICT` is always fixed, never deferred; (3) ageing trackers and deep chains are check-platform rows. The classifier reports a refusing safeguard as `followup_deferral_block` on `medium_only_fix_in_parent`, and the merge gate refuses the deferral on the same reading. Never re-file the ORIGINAL findings in a new tracker: that is the recursive cascade hstack#317→#319 hit on 2026-04-28.

**Theme trackers (`review.medium_trackers.mode: theme`; theme-medium-trackers, QTP DECIDED #18222 c7273961784 + c7273970531).** The knob is read from the BASE branch's `.hstack.yaml` and defaults to `per_parent`: one tracker per parent PR, everything above unchanged. A repository that sets `mode: theme` (with an optional `default_theme`, default `other`, and an ordered `themes:` map of name to path globs; the theme whose globs match the most of the parent's changed files wins, the first listed on a tie) batches its deferred MEDIUMs into theme trackers, titled `Deferred MEDIUM findings, theme <theme>`, instead of one per parent. A tracker holds at most 16 KB of OPEN sections (`BODY_BYTE_LIMIT`; OPERATOR RULING 2026-12-13, DECIDED on QuantTradingPoule#18222, c7666382663), so one follow-up can always fix and close it: a new section joins the newest open tracker of its theme with room, else rolls to a NEW one, and a section over the cap alone is a tracker of its own; a theme may hold N open trackers, sealed and closed in any order:
- **A section per parent, as a COMMENT.** The tracker body is a header only and is never edited by a deferral. Each deferral posts its own comment whose first line is `## Parent #<parent>`, then `owner:`, ``**Source SHA:** `<sha>` `` and the verdict's MEDIUM lines verbatim; a repeat round posts a NEW section comment with the new Source SHA (`deferral_restamp.py`, the same command as above). The parent's cross-link is unchanged (`MEDIUMs deferred to issue #<tracker>`), and the merge gate reads the parent's OWN section whose Source SHA matches it, never the first Source SHA in the issue.
- **Built by the tooling, never by hand.** The daemons' defer steps, the re-stamp and the watchdog write sections through `PYTHONPATH=scripts python3 -m codex_own_pr.deferral_theme_tracker --repo <owner/repo> --parent <parent> --base-ref <baseRefName> --owner <who> --source-sha <head-sha> --verdict-file <verdict-file>`, which picks the theme, files a tracker only when no open, unsealed one has room for the section, posts it, reads it back, and prints `{"number": N, "created": …, "theme": …, "posted": …}`; exit 3 means the base is `per_parent`, so file with `deferral_tracker_key` as above. Never post a section, a seal or a tick with `gh issue comment` by hand, and never edit a tracker body.
- **Only writers count.** A section or a seal counts only when its author has `write`, `maintain` or `admin` permission on the repository (the Actions bot counts as `write`); a comment from any other author, or a permission lookup that fails, refuses the read naming the author, never a silent skip. Sections posted after the first seal never count.
- **A pickup seals the tracker.** The session that picks up a theme tracker runs the pickup check with its follow-up PR, `python3 scripts/check_deferral_duplicate.py --pr <parent> --head <sha> --resolving <tracker> --seal-pr <follow-up-pr>`, where `<sha>` is the section's own `**Source SHA:**`, also when the parent's head moved after its deferral: a workable pickup posts `**Sealed by:** #<follow-up-pr>`, and the next deferral of that theme opens a new tracker.
- **A follow-up names its sections; one merge ends the tracker.** A follow-up of a theme tracker is titled after the TRACKER (`Follow-up MEDIUMs from #<tracker>`, or the forms of step 6 with the tracker's number) and carries a line of its own `Sections: #<parent>, #<parent>` naming the parents whose sections it fixes. Its originals are the MEDIUMs of EVERY counted section of the tracker, not only the sections it names, graded as above, so an UNRESOLVED original in any counted section blocks it like a HIGH. When it merges, the Medium Defer Watchdog ticks those sections done (`**Sections done by:** #<follow-up-pr>`, counted only from the Actions bot). `Fixes #<tracker>` is allowed once the tracker is SEALED and its `Sections:` name counted sections there; when that follow-up merges the tracker closes, whatever sections are left unticked, and is never reopened. A follow-up that leaves the tracker open writes `Refs #<tracker>`, its `Sections:` line and a `Partial: <the open sections>` line, and `check_followup_closes_tracker` refuses the rest.
- **One open section per parent** (medium-followups row 2). A later deferral of a parent that already has an open section keeps its verdict's lines verbatim (the merge gate needs every record), and each `Previous-round MEDIUM <n> (verdict on <sha>) is unresolved on this head` line in it is read back to its ORIGINAL, the earlier section's finding, once, through any chain of rounds (`_deferral_theme_carry`). Right after the post, the section writer ticks each earlier OPEN section of that parent whose originals are all carried into the new one or graded resolved or withdrawn in its verdict's `### PREVIOUS ROUND`: one `**Sections superseded by:** #<tracker> comment <j>` comment naming the superseding section, a `- Parent #<p> at <sha> comment <i>` line per superseded section, and where each original went. If any original is neither carried nor graded, both sections stay open and nothing is ticked. A supersede tick counts only from a writer, and a superseded section no longer counts toward the 16 KB cap.
- **A description-only MEDIUM: correct the description first** (medium-followups row 6). A MEDIUM that cites no file (`[(unspecified)]`, or the PR description or body) quotes the PR description, and after the merge that description is history, so no follow-up can fix it. Before you defer, correct the description so the claim is true or gone. Editing the body is not a push, so the verdict on the head stays valid and no new review round starts. Then every section writer reads the live description and its edit history. If none of the claims the finding quotes are left (a claim is a quoted span the description held in some version), the finding goes into the section verbatim under `### Fixed in the description`, already ticked, with a `fixed in the description; removed claim: <claim>` line, and no follow-up grades it. If a claim is still there, if no quoted claim is readable, or if the description cannot be read, the finding is an ordinary open original. A finding that cites a file is never handled this way. A MEDIUM about the description that the verdict anchored at a file is still graded on the head: after correcting the description, rerun the exact Agent Review job on the same head (`gh run rerun --job <id>`), and the body-only delta grades it resolved on evidence that names the PR description (seen in a consumer). If every MEDIUM of the parent would be ticked, all of them stay open originals, because a section with no original cannot be read. hstack's verdict format has no `pr-description` class yet, so the writer recognises the finding by its citation (`codex_own_pr._theme_description_fixed`).
- **Lifecycle: open on the first deferral, close once, never reopen** (OPERATOR RULING 2026-12-01, hstack#5572: *"when a tracker issue is merged it closes, if there is no new deferral tracker around it it does not open"*). Nothing pre-creates a theme tracker: the first deferral of a theme files one when no OPEN, unsealed tracker of the theme can take its section. The follow-up that closes it closes it once. A closed tracker never takes, blocks or dedupes a later deferral, which files a NEW tracker; no tooling reopens one.
- **Splitting an over-cap tracker; seal-by-split** (OPERATOR RULING 2026-12-13, DECIDED on QuantTradingPoule#18222, c7666578944, "Grade first, then split"). A tracker filed before the 16 KB cap with more open sections than that is graded first, then broken down by `PYTHONPATH=scripts python3 scripts/deferral_theme_split.py --repo <owner/repo> --tracker <N> --dry-run` (the plan; it writes nothing), then the same without `--dry-run`. Its OPEN sections move in order, verbatim, onto new trackers of the theme holding at most 16 KB of open sections each, each gaining one `Moved from #<N> (section of parent #<pr>)` line; a follow-up names the NEW tracker. The old tracker gets one `Split into #a, #b` comment and is closed by the tool, never by hand: that close (seal-by-split) is discharged only while every open section is counted verbatim on the named trackers, which the Medium Defer Watchdog and the `issues_theme_split/<N>` board row check. It refuses a sealed tracker and any section it cannot read or attribute to a writer; ticked sections stay; a re-run after a crash posts nothing twice.
- **Opting in.** A consumer turns `mode: theme` on only after every hstack theme-tracker PR is synced and its own tracker readers (repo-local scripts that parse tracker titles or `Source SHA` lines) read sections; turning it on earlier lets a reader that only knows per-parent trackers misread a theme tracker. `hstack sync` refuses a malformed knob naming the key.

## HStack sync propagation merges (consumer-side)

**Open the sync PR with a CLAIM-FREE body (CRITICAL — keeps it daemon-drivable).** The body MUST be mechanical: NO per-file assertions about what any synced file does, refuses, or excludes. A body that describes — or appears to contradict — a synced canonical file trips Agent Review **rule 7** (`DESIGN_CONFLICT` on body-vs-diff contradiction). Because the consumer cannot change canonical bytes, that `DESIGN_CONFLICT` is **un-dispatchable**: it blocks the very sync the own-PR daemon is meant to complete, so the daemon escalates instead of merging. Keep the title `chore: hstack sync <version>`, apply the `hstack-sync` label, and use a body of this exact shape (no more, except the lines `hstack sync` prints for it, below):

> Mechanical `hstack sync` to hstack v\<version>. Re-renders the managed files; consumer overlays (`.hstack.yaml` `sync_exclude`) unchanged. Per the hstack-sync contract, Agent Review findings on managed (canonical) hunks are filed upstream (`REDIRECT_TO_HSTACK`), not patched here.

When `hstack sync` (or `hstack sync --prune-retired --apply`) printed lines starting `- Retired by hstack:`, copy each one, unchanged, under that paragraph. Each names a managed workflow hstack no longer ships, what the sync did to the file, and the changelog entry; without it the reviewer sees a CI workflow deleted with no reason given and may block the sync (hstack#6256). Only the run that writes prints them, once: keep its output. Add nothing of your own about the file. Copy its lines starting `- Own caller` or `- NOT READ` the same way: they name the consumer's own files that use a definition this version removes or changes (hstack#7543), which no hunk of the diff shows.

If a sync PR did get a `DESIGN_CONFLICT` on a managed (non-drifted) hunk because of an editorializing body, the fix is NOT to dispatch it (you cannot — it is canonical content): replace the body with the claim-free shape above and re-push a fresh SHA so Agent Review re-runs; the finding then routes to `REDIRECT_TO_HSTACK` and the daemon completes the merge. (Origin: QTP#2578 — a verbose body asserting which overlay "remains excluded" while the synced `own-pr.md` described that file's canonical behavior produced a blocking `DESIGN_CONFLICT`; a claim-free re-push let the daemon merge it unattended.)

A consumer `hstack sync` PR re-renders hstack-managed (canonical) files from a newly pinned version. The consumer-side Agent PR Review does NOT score findings against those byte-exact canonical hunks — it lists them in a non-blocking `### REDIRECT_TO_HSTACK` section instead (canonical defects must be fixed upstream in hstack, never patched in the consumer, or the next sync drops the patch). `guarded-gh-pr-merge.sh` deliberately REFUSES to merge a propagation PR carrying a `REDIRECT_TO_HSTACK` section until those candidates have been filed upstream AND a top-level `HStack sync Agent Review redirected to hstack#<N>` audit comment cites the verified hstack issues.

`bash scripts/pr-finish-sync-redirect-merge.sh <pr>` performs both steps in one shot: it runs `hstack-sync-review-feedback.py` (files the canonical-bug candidates as hstack issues — idempotent, reuses an existing issue — and posts the audit comment), then merges via `guarded-gh-pr-merge.sh`. Use it for any PR that is an hstack propagation — detected by a sync title (`chore: hstack sync` / `Sync HStack`) OR the `hstack-sync` label — whose review carries a `REDIRECT_TO_HSTACK` section. On a plain (non-propagation) PR the feedback step is a self-skipping no-op, so it is always safe to call.

- **The `hstack-sync` label** is the explicit, handler-agnostic propagation signal (parallel to `ultramerge`): `gh pr view <pr> --json labels --jq 'any(.labels[]; .name == "hstack-sync")'`. `guarded-gh-pr-merge.sh` honors it as an alternative to the sync-title heuristic. Apply with `gh pr edit <pr> --add-label hstack-sync`; an operator applying it manually owns confirming the "pure canonical propagation" precondition.
- The label does NOT bypass real findings: a propagation PR with HIGH/MEDIUM/DESIGN_CONFLICT findings on consumer-local (non-canonical) code is still gated normally. The sync exemption only ever waives canonical-only (redirect) feedback.
- `HSTACK_SYNC_AUTO_REDIRECT_DISABLED=1` skips the upstream-filing step (operator files manually); `HSTACK_SYNC_LABEL_DISABLED=1` makes `guarded-gh-pr-merge.sh` ignore the label (title-only detection).

## Ultramerge Mode (PER-PR OPT-IN — operator-confirmed velocity override)

A PR is in **ultramerge mode** when its labels include the literal `ultramerge` label. Apply with `gh pr edit <pr> --add-label ultramerge`; revoke with `--remove-label ultramerge`. **The label is HANDLER-AGNOSTIC: ANY handler that touches the PR — codex own-PR daemon, Claude own-PR daemon, interactive Claude Code session, interactive codex CLI session, or a human operator running `gh pr merge` — MUST read the label (`gh pr view <pr> --json labels --jq 'any(.labels[]; .name == "ultramerge")'`) BEFORE deciding the merge path and apply this workflow when the label is present.** The label is the single source of truth; daemon-side convenience flags are sugar over the bulk operation, and an interactive session that touches a labelled PR must honor it without re-launching the daemon. The daemon's per-PR cycle reads the labels before constructing the prompt and appends the keyword to the slash-command (e.g. `/own-pr 1452 ultramerge`). When the agent's PR session is invoked with this token, or when an interactive caller observes the label, the MEDIUM-Deferral Workflow above extends to **HIGH findings** as well:

* **Any verdict with HIGH ≥ 1 AND DESIGN_CONFLICT = 0** triggers the same workflow as a MEDIUM-only verdict: file a `deferred-medium` tracking issue capturing the HIGH findings, cross-link on the parent, merge the parent. A normal follow-up PR (at the owner's discretion, or the next own-pr session) lands the fix and closes the issue.
* `DESIGN_CONFLICT` findings still block — they require user judgment per the Escalation Contract and ultramerge does NOT override that.
* The tracking-issue title is `Deferred HIGH findings from #<parent>` (or `Deferred findings from #<parent>` when the verdict has mixed severities) so the audit trail names the original severity. The cross-link first line on the parent is `HIGHs deferred (ultramerge) to issue #<N>` (or `findings deferred (ultramerge) to issue #<N>` for mixed).

**No inheritance.** The follow-up PR that lands an ultramerge deferral's fix does NOT inherit the `ultramerge` label. When the daemon next polls and reaches that PR (or a legacy `Follow-up <severity> from #` PR), normal merge rules apply: HIGH blocks, MEDIUM/LOW deferral works as in the standard workflow's "No recursive deferral" clause (fix in-PR or escalate). This single-level bound prevents the recursive cascade the standard rule forbids — re-deferring a deferral's own findings would create an infinite chain.

**When ultramerge is appropriate vs not.** The rule explicitly overrides the "HIGH = absolute merge block" safety invariant from CLAUDE.md and ships code with known HIGH findings deferred to a `deferred-medium` tracking issue. Use it when:

* The HIGH findings are CONTAINED to the parent PR's diff (not blocking unrelated work).
* The operator has explicitly chosen velocity over the standard guardrail (the `ultramerge` label is the durable signal — visible in GitHub UI).
* The deferred HIGH will be ACTIVELY DRIVEN — filing the tracking issue and abandoning it is the worst outcome.

Do NOT use ultramerge when:
* The HIGHs touch security-critical surface (SQL safety, LLM trust boundaries, signing, auth).
* The HIGHs describe a regression versus `main` (would be shipped broken).
* `DESIGN_CONFLICT` is present — those always escalate.

**Daemon convenience flag.** Operators who want every PR in a daemon's watchset to inherit ultramerge can pass `--ultramerge` to `daemon start`. The flag is auto-labeler convenience: the daemon adds the `ultramerge` label to each PR it picks up (idempotent — re-adds are no-ops). The per-PR label remains the single source of truth — the daemon flag is sugar over the bulk operation `gh pr list --state open --json number | jq '.[].number' | xargs -I{} gh pr edit {} --add-label ultramerge`.

**Operator audit trail.** When an ultramerge deferral fires, the deferral comment on the parent MUST start `HIGHs deferred (ultramerge) to issue #<N>` (note the `ultramerge` keyword) so operators reading PR history can identify which merges weakened the standard gate. Each deferred HIGH carries its `file:line` citation verbatim from the review.

**Ultramerge does NOT waive the pre-merge preconditions** (see CLAUDE.md "Pre-merge preconditions" above). Tests MUST still pass on the current head SHA AND a verdict comment MUST exist referencing the current `headRefOid`. Ultramerge ONLY relaxes Rule 1 (the HIGH-finding merge block) — it allows HIGH findings to be deferred via the same workflow as MEDIUMs. Run `bash scripts/pr-merge-preflight.sh <PR>` before any final merge and use `bash scripts/guarded-gh-pr-merge.sh <PR>`, regardless of whether the `ultramerge` label is applied. rc=0 from preflight is necessary but NOT sufficient — apply the standard severity gates (Rule 1 unless `ultramerge`, Rule 2/3 deferral, DESIGN_CONFLICT escalation) to the verdict CONTENT after preflight passes.

**Hard gates that NEVER waive (even under ultramerge).** Ultramerge relaxes ONLY Rule 1. Each gate below must INDEPENDENTLY hold; if any fails, the PR is **not** ultramerge-able — fix the gate, do not route around it. Verify all four before applying the label or merging a labelled PR:

1. **Every test lane that RAN is `SUCCESS`.** A relevant lane reported `SKIPPED` did NOT exercise the change — that is a `select-lanes` routing problem to investigate, not a pass. A SKIPPED-but-relevant lane blocks; never read a skip as green. (`gh pr view <pr> --json statusCheckRollup` — inspect each lane's `conclusion`, treating `SKIPPED` on a relevant lane as a block, not a pass.)
2. **`agent-review` ACTUALLY RAN (verdict PASS or FAIL — both fine).** A `SKIPPED` `agent-review` means ZERO independent review happened and is **NEVER** ultramerge-able, regardless of the label. Ultramerge defers *reviewed* HIGH findings; it never substitutes for the review existing. If `agent-review` is `SKIPPED`, re-run it — do not merge.
3. **No `ruff` / `mypy` / `pytest` failures** on the current head SHA. Lint/type/test failures are not "findings to defer" — they block unconditionally.
4. **`mergeStateStatus` is mergeable (`UNSTABLE`, not `BLOCKED`).** The guarded merge must succeed WITHOUT `--admin`. `UNSTABLE` (only the `Agent PR Review` check red) is fine; `BLOCKED` (failing required check, conflict, or missing approval) is NOT — ultramerge never forces a branch-protected merge.

These are the standard CLAUDE.md "Pre-merge preconditions": ultramerge inherits ALL of them and adds no exception beyond Rule 1. The label answers "may a *reviewed* HIGH be deferred?" — it never answers "may review/tests be skipped?" (always no).

## Prefer the architectural fix over escalation (CRITICAL — hstack#502)

Before posting `USER DECISION REQUIRED:`, ask yourself: *is one of the options I'm about to escalate also a permanent code-level fix I could just apply?*

If yes, **do that fix** instead of escalating. The architectural fix is the right path even if:

- It's more invasive than other options (a 30-minute refactor beats a procedural override).
- It touches more files than the smallest possible change.
- The user might have accepted a quicker override based on precedent.

**Examples of "architectural fix > escalation":**

- **Ownership conflict on a file** ("file lives in agent X's domain, sign-off pending"): refactor the file to the correct owner's domain rather than asking for a sign-off. This permanently removes the ambiguity.
- **Procedural review finding** (sign-off, request approval, ownership): if removing the structural cause closes the finding entirely, do that.
- **Multi-cycle reviewer flip-flop on the same lever**: change the lever's *shape* (different signal, second endpoint, stored prior state), not its *parameter value*. See "Step-Back Discipline" in `CLAUDE.md`.

**Self-check before escalating** — refuse to post the escalation comment if ALL of the following are true:

1. Your escalation comment lists ≥ 2 options.
2. At least one option is a code-level fix YOU could implement (refactor, file move, type change).
3. That option's stated downside is "more invasive" or "touches more files" — NOT "incorrect", "breaks X", or "needs user judgment".

If those three hold, you've already admitted the architectural option is correct and chose lazy. Take the architectural option.

**When escalation IS the correct path** (do not refactor in these cases):

- The decision is genuinely product/policy that requires user judgment ("should we add new feature X?", "is this trade-off acceptable?").
- All technical paths have unacceptable downsides the user must rank.
- The fix requires permissions or secrets the agent doesn't have.
- The reviewer's finding is a `DESIGN_CONFLICT` severity — those auto-escalate per `CLAUDE.md` and MUST NOT be silently patched.
- A genuine flip-flop trigger has fired (3+ rounds on the same file+function+lever, or a directly-contradicting cycle N vs cycle N-2 reviewer ask) and the redesign is non-obvious — see Step-Back Discipline.

**Why this matters:** QTP PR #1800 cycle 3 cost ~12 hours of PR park time waiting for a user decision on (A) override / (B) sign-off / (C) refactor — when the agent itself recommended (A) only because (C) was "more invasive (~30 min)". After user pushback ("WHAT DID I TELL IN THIS CASE????"), (C) took ~10 minutes from prompt to green quality gate. Diff-size-minimization is a coding heuristic; it is NOT an escalation heuristic. When the proper fix is in reach, take it.

See user-memory entries `feedback_handle_reviewer_edge_cases`, `feedback_no_lazy_fixes`, `feedback_no_lazy_proper`: *"fix properly rather than escalating; makes software more robust."*

### Check that the choice is really the operator's

Before posting `USER DECISION REQUIRED:`, check that the choice is really the operator's: post only when all three hold.

1. It is genuinely a user decision, not a technical question the evidence settles.
2. No listed option is a code-level fix (refactor, file move, type change) you could apply yourself. If one is, take it.
3. Your framing matches what the reviewer actually asked.

An unnecessary escalation parks the PR for hours (hstack#502). Look twice when the PR has gone through 3+ review cycles, when cycle N reverts a value cycle N-2 set, or when your draft calls one option "more invasive" and another "quicker": that framing is the sign of an avoided fix.

## Escalation Contract

Use a top-level GitHub PR comment when:

- an automated review finding looks like a false positive or design tradeoff
- a human reviewer asks for a product or policy choice rather than a straightforward code fix
- the PR is blocked on permission, secrets, or another user-only action

The comment must include:

1. First line: `USER DECISION REQUIRED: <short blocker summary>`
2. `Escalation:` one-line blocker summary
3. `Why blocked:` exact constraint or conflicting requirement
4. `Evidence:` file paths, checks, review excerpts, or command results
5. `Decision needed:` the smallest concrete yes/no or choice the user must make
6. `Next step after reply:` what the agent will do once the user answers

The first line must be literal top-level text. Do not put it in a
blockquote, bullet, code fence, markdown heading, or quote-reply block;
daemon status keys off that operator-visible marker. If you accidentally
post a malformed quoted variant, immediately post a corrected top-level
comment instead of relying on the malformed one.

Example opener:

```text
USER DECISION REQUIRED: review finding appears to be a false positive in PR #1452
Escalation: agent-review requests a guard that already exists in the submission path
```

Do not move the decision to email by default. The PR thread is the system of record, and GitHub notifications are the alert path.

### Resolving an escalation — the `DECIDED:` sentinel (hstack#943)

When the operator's chat response resolves a previously-posted `USER DECISION REQUIRED:` marker AND you act on it (merge, close, defer, file upstream, take option A, accept tradeoff, etc.), you MUST post a top-level PR comment whose first line is `DECIDED: <option>` summarising the choice on one line. The payload after the colon is free text for humans skimming — no parser keys off its shape in v1.

This sentinel is the canonical declarative resolution signal. Both the SessionStart hook (`claude-hooks/surface-escalations.sh`) and the codex own-PR daemon's classifier (`has_decided_sentinel_after` in `codex_own_pr/snapshots.py`) read it as their PRIMARY "settled" check — the legacy operator-reply / closed-after-marker heuristics remain as fallback for threads that pre-date the sentinel. Posting the sentinel keeps both consumers in lockstep so the same escalation never re-banners after it has been acted on.

Author is intentionally NOT gated: fleet repos are private, only the operator and operator-owned agents have write access, and the one-place declarative signal is what prevents two heuristics from drifting apart. The operator may also type `DECIDED:` manually when settling via the GitHub UI or out-of-band; agents posting after a chat decision is the most common path.
<!-- END AGNOSTIC CORE -->

## Recommended Entry Point

Codex is the default executor for ambiguous "summon daemon" wording — use the Claude executor only when the user explicitly names Claude. Pick the executor first — see CLAUDE.md "Claude daemon vs codex daemon — never confuse these (CRITICAL — hstack#484)" for the rules. The two daemons are NOT interchangeable: codex bills the operator's OpenAI account; the Claude daemon bills the operator's Anthropic account. The named-script split is the code-level guarantee.

### Claude executor

Unattended wake-up behavior — drives every actionable open PR via `claude --dangerously-skip-permissions -p "/own-pr <pr>"`:

```bash
bash scripts/claude-own-pr-daemon.sh start
```

Watch-set management (empty file = drive every open PR):

```bash
bash scripts/claude-own-pr-daemon.sh watch add 1452 1453
bash scripts/claude-own-pr-daemon.sh watch remove 1452
bash scripts/claude-own-pr-daemon.sh watch list
```

Lifecycle:

```bash
bash scripts/claude-own-pr-daemon.sh status      # line 1: `executor: claude`
bash scripts/claude-own-pr-daemon.sh restart
bash scripts/claude-own-pr-daemon.sh stop
```

Implementation: self-contained bash daemon. State at `~/.claude/<env_var_prefix-lower>-pr-daemon/`. No multi-agent supervisor / no salvage-push / no per-cycle worktree pool — those are codex-executor features (see the Codex executor section). The Claude daemon spawns one `claude` process per actionable PR up to `CLAUDE_DAEMON_MAX_CONCURRENT` (default 2) and lets each session own its own worktree via the operating contract above.

### Codex executor

One-shot single-PR run:

```bash
bash scripts/codex-own-pr.sh <pr-number-or-url>
```

Optional extra instructions can be appended:

```bash
bash scripts/codex-own-pr.sh 1452 "Prefer the smallest safe fix; avoid frontend churn."
```

For pasted batches, use the sequential batch wrapper:

```bash
bash scripts/codex-own-pr-batch.sh 1452 1453
```

or:

```bash
printf '%s\n' 1452 https://github.com/.../pull/1453 | bash scripts/codex-own-pr-batch.sh
```

To take every currently open PR sequentially:

```bash
bash scripts/codex-own-pr-batch.sh --all-open
```

Use `--` to pass extra instructions to every PR run:

```bash
bash scripts/codex-own-pr-batch.sh 1452 1453 -- "Prefer the smallest safe fix."
```

For actual unattended wake-up behavior, use the daemon:

```bash
bash scripts/codex-own-pr-daemon.sh start --all-open
```

Single-PR daemon mode works too:

```bash
bash scripts/codex-own-pr-daemon.sh start 1452
```

Useful management commands:

```bash
bash scripts/codex-own-pr-daemon.sh status      # line 1: `executor: codex`
bash scripts/codex-own-pr-daemon.sh stop
```

Implementation: Python package under `scripts/codex_own_pr/` with multi-agent supervisor mode, per-cycle worktree pool, salvage-push contract, and the `--engine claude` legacy flag. State at `~/.codex/<env_var_prefix-lower>-pr-daemon/<digest>/`.

The legacy `--engine claude` path swaps the per-PR executor to the `claude` CLI while keeping the codex Python supervisor in charge. That flag exists for power users who want the codex daemon's richer plumbing with a Claude-billed executor; operators reaching for "Claude daemon" almost always want the simpler `claude-own-pr-daemon.sh` entry point above.

## Trigger Mapping

- `own pr daemon <pr>` means daemon mode for the provided PR refs
- `start own-pr daemon <pr>` means the same daemon mode
- `start own-pr daemon --all-open` means Codex daemon mode for every currently open non-draft same-repo PR
- plain `own pr <pr>` is a one-shot ownership run and must not be treated as unattended daemon mode
- if the user wants unattended wake-up behavior, the request must explicitly include `daemon`

**Executor selection from trigger phrases (CLAUDE.md hstack#484 is canonical):**

- "Summon Claude daemon" / "summon claude" / "claude on all prs" → `bash scripts/claude-own-pr-daemon.sh start`. Not `codex-own-pr-daemon.sh ... --engine claude`. The named script.
- "Summon Codex daemon" / "launch codex daemon" → `bash scripts/codex-own-pr-daemon.sh start ...`. The named script.
- Plain "summon daemon on PR #N" with no executor named → Codex daemon: `bash scripts/codex-own-pr-daemon.sh start <pr>`.
- Plain "summon daemon on all PRs" with no executor named → Codex daemon: `bash scripts/codex-own-pr-daemon.sh start --all-open`.

## Batch Semantics

- The batch wrapper runs PRs sequentially, not in parallel
- It deduplicates repeated PR references
- `--all-open` expands to every currently open non-draft same-repo PR number at launch time
- It skips unsupported fork PRs instead of letting one fork stop later same-repo PRs in the batch
- A PR that reaches the terminal state `blocked on explicit user decision` counts as handled and does not stop later PRs in the same batch
- It stops on the first non-skip PR run that exits non-zero
- A policy-required escalation still happens in the relevant PR thread via top-level comment
- After one PR fully completes, the batch moves to the next

## Daemon Semantics

Shared by both daemons:

- The daemon is the actual wake-up mechanism; it polls GitHub and re-invokes the agent when a watched PR changes
- It watches explicit PR refs and/or every currently open non-draft same-repo PR (`watch.txt` empty for the Claude daemon; `--all-open` for the codex daemon)
- It keys reruns off substantive PR state changes such as head SHA, review state, top-level comments, inline review-thread feedback, and checks
- Its own `USER DECISION REQUIRED:` escalation comments must not wake a blocked PR by themselves
- Once a run posts a new `USER DECISION REQUIRED:` escalation, the daemon treats that PR as blocked until a newer external reply in comments/reviews or a head-SHA change arrives

**Codex executor specifics:**

- State under `~/.codex/<env_var_prefix-lower>-pr-daemon/<digest>/`
- Runs sequentially so one worktree owns one PR at a time
- `--max-runs-per-pr` caps how many Codex wake-ups a PR can consume in one daemon lifetime; default is `40`
- Multi-agent supervisor mode + salvage-push contract are codex-only (see sections below)

**Claude executor specifics:**

- State under `~/.claude/<env_var_prefix-lower>-pr-daemon/`
- Concurrent: spawns up to `CLAUDE_DAEMON_MAX_CONCURRENT` (default 2) sessions in parallel; each session owns its own worktree via the operating contract above
- No `--max-runs-per-pr` cap (rely on the USERBLOCKED probe + open-PR set bound to terminate)
- No multi-agent supervisor / no salvage-push — the bash daemon's surface is intentionally smaller than the codex Python module's

## Multi-Agent Supervisor Mode (codex executor only — hstack#421)

A SINGLE daemon runs as ONE agent identity (resolved from `OWN_PR_DAEMON_AGENT`, the `daemon`/`cto` mapping in `.hstack.yaml`'s `agents:` block, or the worktree's basename). With `--all-open`, the daemon's cross-agent boundary check fail-CLOSED skips every PR whose head branch starts with a DIFFERENT agent's prefix. So `--all-open` on its own only covers PRs owned by the calling daemon's identity.

For mixed-owner PR sets (for example, branches owned by two different configured agent slugs), use the supervisor:

```bash
bash scripts/codex-own-pr-daemon.sh start --all-open --multi-agent
```

What `--multi-agent` does:

- Enumerates every open PR via `gh pr list` and groups them by branch-owner agent identity (the same `resolve_head_ref_owner_identity` resolver the daemon uses, so `medium-followup-from-<N>` chains through to the parent's owner).
- Spawns one CHILD daemon process per agent group, each with `OWN_PR_DAEMON_AGENT=<agent>` exported. Each child uses the existing single-agent code path UNCHANGED, so the cross-agent guard stays fail-CLOSED inside every child.
- Persists supervisor state at `~/.codex/<segment>/supervisors/<digest>.json` listing per-child PIDs, agent slugs, and PR refs.
- Per-child state dirs and lock paths are agent-scoped (digest carries an `-<agent>` suffix), so two children for the same repo never collide on the singleton lock.

Management:

```bash
bash scripts/codex-own-pr-daemon.sh status --multi-agent  # aggregated status across children
bash scripts/codex-own-pr-daemon.sh stop --multi-agent    # stops every tracked child + clears supervisor state
```

Operator notes:

- Without `--multi-agent`, the daemon behaviour is bit-for-bit identical to before (no path changes, no env changes); legacy single-agent invocations are not affected.
- Starting a supervisor refuses while a legacy single-agent daemon is already running for the same repo. Stop the single-agent daemon first so scoped children cannot overlap existing workers.
- `--all-open` with `--multi-agent` covers every agent group in the open-PR set. PRs whose head branch prefix doesn't resolve to a known agent (`fix/...`, `feature/...`, external contributor naming) land in the supervisor's `unowned_prs` list and are NOT covered by any spawned child — surfaced loudly at start time and in `status --multi-agent` output.
- Child daemons inherit `--interval`, `--max-runs`, `--max-concurrent`, `--model`, and any extra-instructions tail from the supervisor invocation. Per-child tuning is not yet exposed; rerun `daemon stop --multi-agent` + `daemon start --multi-agent` with new flags to retune.

## Salvage-Push Contract (codex executor only — operator awareness)

When a daemon-child cycle dies before its cleanup trap can run normally (SIGKILL, runtime cap, idle timeout, crash), two salvage paths recover unpublished local commits to the PR head before quarantining the worktree slot:

1. **Cleanup-trap salvage** (`templates/scripts/codex_own_pr/child.py`): runs at exit-time on the worktree's CURRENT HEAD. If HEAD is ahead of `origin/<pr_head>` AND `git merge-base --is-ancestor` confirms a fast-forward path, it pushes via explicit refspec (`HEAD:refs/heads/<pr_head>`).
2. **Pre-checkout runner salvage** (`templates/scripts/legacy/codex-own-pr.sh.bak` `reset_local_checkout_branch_if_allowed`): runs at the START of the next cycle on the dormant `refs/heads/own-pr/<pr>/<slug>` branch left over from the dead cycle. Same fast-forward-only contract.

**What this means in practice:** the salvage push will publish ANY ahead-only commits on a fast-forward path — including in-flight fix commits the agent created before dying, not just the safe stale-base merge from Step 0. This is the explicit canonical design (hstack#264, hstack#270 / v0.8.0) and reflects the user-direction "the recovery is the primary contract; a notification or stricter-shape gate that defeats it would let work get stuck in `.incidents/` indefinitely."

**Safety boundaries the salvage WILL refuse:**

- Diverged history (local is NOT a fast-forward of remote) — a force push would be required and could destroy upstream work.
- `git merge-base --is-ancestor` returning rc>1 (missing object, corrupt index, permission) — surfaced as an unhealthy-repo diagnostic, not as a benign "diverged" no-op.
- Non-fast-forward push failures (concurrent push raced us) — surfaced with the underlying `git push` transcript.

**Operator awareness:** when reviewing a PR whose head moved without a corresponding commit-author push, check the comment thread for the `🤖 own-pr daemon: salvaged orphan local commits` body. Salvaged commits are real commits on the PR head that the agent never explicitly pushed; they should still pass review, but reviewers should look at them with the same scrutiny as any other commit. If a salvaged commit appears partial or wrong, the in-flight work that produced it is preserved as a labeled stash entry in the worktree at exit-time (`auto-stash daemon-child pid=… <branch>`); recovery is the OPERATOR's, from a human shell (`cd <slot> && git stash list | grep -F "<label>"`): the agent Bash hook refuses every `git stash` form, so an agent reports the label instead of reading the stash itself.

For the design discussion of broad vs narrow salvage shape (and why narrow was discussed but broad shipped), see hstack issue #269.

## Wrapper Expectations

The wrapper (single-PR runner OR per-cycle daemon spawn) should:

- verify it is running from a worktree, not the repo's shared primary checkout
- refuse fork-based PRs until it knows how to update the contributor head branch safely
- check out the PR into a per-worktree local ownership branch that tracks the PR head branch
- set the required git / GitHub identity
- invoke the executor (`codex exec` for the codex daemon, `claude --dangerously-skip-permissions -p` for the Claude daemon) with an explicit ownership-through-merge prompt
- instruct the agent to use PR comments for escalations
- instruct the agent to start escalation comments with `USER DECISION REQUIRED:`
- for batch runs, call the single-PR wrapper once per normalized PR ref and print a compact end summary (codex executor; the Claude daemon does not have a batch wrapper — run multiple `claude` sessions concurrently via the daemon's `MAX_CONCURRENT` instead)
- for daemon runs, poll GitHub state and re-run the executor on meaningful PR changes until merge, explicit blocker, or (codex only) the configured max-run cap

## Closeout

When the PR merges, follow the post-merge sequence in `docs/post-merge-sequence.md` immediately (consumers that have not yet adopted the canonical docs group define the sequence in `CLAUDE.md` instead).

When the issue the PR fixes concerns a future event (a scheduled run, an expiry, a deadline), the issue is not done at merge: follow "Future events: prove now, check the real event" in `.claude/commands/fix-gh-issues.md` before saying waiting, blocked or resolved.
