# Engineering Standards

Canonical engineering rules for every hstack-adopting repo. Terse by design: each rule is a bold lead, the rule, and why it exists. Rules marked *where X is used* apply only to stacks that have that surface; the rest are fleet-wide. These sit alongside the shared Architecture & Design Principles in `CLAUDE.md` — this doc is the deeper backend/data/frontend contract.

## Code size limits

Fleet-wide caps on unit size. The function cap binds functions a PR adds or rewrites from scratch; the file cap binds files a PR adds, and existing files it pushes from under the cap to at or over it. Existing oversized units shrink through a dedicated `bulk-shorten` sweep, never as drive-by churn on unrelated PRs.

- **Functions stay under 30 executable lines.** Count lines of code in the body — blank lines, comments, and docstrings do not count. A function that would reach or exceed the cap extracts its sub-steps into named private helpers. Why: a function that fits on one screen can be read, tested, and reviewed as a single unit; a long body hides state threading and duplication that helper names would expose.
- **Files stay under 400 lines.** A module that would reach or exceed the cap splits into submodules or moves helpers into a sibling module. Why: oversized files accumulate unrelated responsibilities, invite merge conflicts, and defeat the reviewer's ability to hold the module in their head.
- **Scope: new units (plus fully rewritten functions).** A PR must not introduce a new function or file at or over its cap; a function rewritten from scratch counts as new. An existing file does not fall under the file cap merely because a PR substantially edits it; it falls under it only when the PR pushes it from under 400 physical lines in the base revision to 400 or more in the head (the boundary is inclusive, and a file already at or over 400 in the base is unchanged by this rule: pre-existing debt, the full-tree gate's business where enabled; `quality.file_cap_crossing: false` restores the added-files-only rule). Touching an existing oversized unit does not oblige shrinking it in the same PR — that refactor belongs in its own `bulk-shorten` PR. Why: retrofitting size caps through unrelated diffs buries the PR's actual change and voids in-flight review verdicts.
- **Scope by language: the caps are CODE conventions.** They apply to every source-code file whatever the language — `.py`, `.ts`/`.tsx`, `.sh` and anything else executable; the extensions are examples, not a whitelist, so a 500-line shell entrypoint is as much a new code file as a 500-line module. **Markdown is exempt**: plan documents, design notes, runbooks and findings notes are prose, and a self-contained plan is deliberately kept in one file so it can be pasted into a fresh session — splitting it into linked fragments makes it *less* findable. Split a document by reader or by subject when that earns its keep, never "for the 400-line cap". Why: the exemption is the precise half of the rule and the inclusion the open-ended half, because naming a closed set of extensions would read new code in an unnamed language as exempt.
- **Exemptions:** generated files, vendored code, lockfiles, data tables / fixtures / seed data, and schema migrations. Test code is held to the spirit, not the letter: prefer fixtures and parametrization, but a scenario test may exceed 30 lines when its arrange-act-assert genuinely needs them, and the 400-line file cap does not gate test suites — split a suite by module when it grows unwieldy. Why: these files derive their length from data or scenario shape, not from missing decomposition.
- **Enforced mechanically for Python, on the diff.** `scripts/check_function_size_cap.py` runs in the CI quality job against the pull-request merge commit: it fails on a Python function the PR introduces or pushes to/over the cap and on a non-test `.py` file the PR adds at/over 400 lines or pushes from under 400 to at/over it (the report names the file, its base and head line counts and the cap, and lists every offender, never only the first), and never reports pre-existing debt the PR did not grow past the cap (a pure rename introduces nothing). The metric is `scripts/function_size_cap.py`. Three `.hstack.yaml` knobs, read from the BASE revision so a PR cannot relax its own gate: `quality.function_size_cap` (default `30`; test functions get twice it; `false` disables the gate), `quality.size_cap_exempt_paths` (directory prefixes such as a migrations tree) and `quality.file_cap_crossing` (default `true`; `false` restores the added-files-only file cap; hstack#4304). Run it locally with `python3 scripts/check_function_size_cap.py --base origin/main`. Other languages stay reviewer-enforced on the diff.
- **Full-tree mode (opt-in).** `check_function_size_cap.py --full-tree` measures EVERY in-scope code file of the revision, not the diff: every Python and shell function at/over the cap and every code file (Python, shell, JS/TS, or an extensionless `#!` script) at/over 400 lines. Test code is outside it entirely — the standard holds tests to the spirit, which a hard gate cannot measure — and so are the exemptions above, files rendered by `hstack sync` (listed in `.hstack-rendered-hashes.json`; measured at their canonical source) and files whose first lines say `@generated` / `DO NOT EDIT`. Shell functions are measured in bash's OWN parse: the file must pass `bash -n`, is then defined (never run) as the body of one function and printed with `declare -f`, and the same counting rule is applied to that rendering — one command per line, so cramming commands onto one line does not shrink a function. A function is a header whose `{` line bash's printer generated; a definition inside `$(…)` (rendered verbatim-like, from column 0) is counted as lines of the function holding it, like an `eval` string. That needs bash >= 5.2 (older bash keeps the inside of `$(…)` as opaque text): `$HSTACK_SIZE_GATE_BASH`, else the first `bash` on `PATH`; an older one fails the step loudly. A shell file bash rejects is reported as an `unmeasurable` violation, never as clean. JS/TS functions are not measured (no stdlib parser), only their files. It fails only when `.hstack.yaml` `quality.full_tree_size_gate: true` at the base or the head (default `false`; a PR may tighten, never relax) — independently of `quality.function_size_cap: false`, which turns off only the diff ratchet — and the canonical quality job runs it as a no-op otherwise. `--enforce --json <file>` writes the conformance worklist whatever the knob says. Why: once a tree conforms, the diff ratchet alone lets debt back in through a rewrite it cannot attribute; the full-tree gate holds the line. Why: a cap only the reviewer checks costs a full review round every time it is missed; a static AST pass costs under a second.

## Hot test modules gain no test

- **A test module every PR appends to is listed in a ledger, and may not gain a test.** `quality.hot_test_modules_ledger` names a JSON file mapping each hot module to the qualified name of every test it may contain (`Class.test_x`, or `test_x` at module level, read from the AST; nested classes and `async def` tests count). A new behaviour goes in its own `test_<behaviour>.py` beside the module; editing or fixing a listed test in place is fine. Why: two PRs that each append to the same module conflict, and the conflict is semantic (both sides' tests must survive), so someone hand-merges the union; one change per file removes the shared edit point, as `changelog.d/` does for release notes.
- **Names, not a count.** A count is bypassed by deleting or renaming one test and appending one: the count stays equal and the append lands anyway. So a name the ledger does not list fails, and a rename fails too (no check can tell it from a delete plus an append). A name the ledger lists that the module no longer has also fails, because each stale name is a free slot: the ceiling only turns downward. A listed path that no longer resolves, or a module that does not parse, fails naming it.
- **Run from the base, on every PR.** `scripts/run_static_gates.py` (the quality job's static-gates step) runs the BASE copy of `scripts/check_hot_test_modules.py` whenever the base sets the knob, and refuses a PR ledger that grants a module a name the base ledger lacks or drops a module that still exists. The check is never left to a test selector, which could miss the PR that breaks it. Unset by default: nothing is checked. Adopt in one PR with `python3 scripts/check_hot_test_modules.py --ledger <path> --write --add-module <module>` plus the knob; it applies from the next PR.

## Test seams

A test that patches a private `_name` of the code under test is pinned to the implementation. A refactor that keeps the behaviour breaks it, and the behaviour it claims to check can hide behind the patch. Operator ruling 2026-10-24 (hstack#3440), fleet-wide:

- **New code takes its dependencies as parameters.** A clock, a sleep, a subprocess runner, a client, a path or a binary arrives as a function or constructor argument, or through an `Options`-style dataclass, so its test passes a fake in instead of patching an internal. Example: `scripts/ai_usage*.py` takes its binaries and paths through `Options`.
- **A PR may not ADD a patch of a private attribute.** The forms counted are `monkeypatch.setattr(obj, "_x", ...)` and builtin `setattr(obj, "_x", ...)`, the string form `monkeypatch.setattr("pkg.mod._x", ...)`, `mock.patch("pkg.mod._x")` and `mock.patch.object(obj, "_x")`, plus any target reached through a private attribute (`monkeypatch.setattr(daemon._state, "x", ...)`). A dunder is a special method, not an internal.
- **The edges stay free.** Environment variables (`setenv`/`delenv`), time, subprocess, filesystem paths and a fake executable on `PATH` are patched through public names, which the rule does not reach.
- **Enforced mechanically, on the diff.** `scripts/check_private_patch_ratchet.py` runs in the CI quality job against the pull-request merge commit and names each new patch with `file:line`. It reads test files only. Existing patches stay and shrink through sweeps; a patch that moves to another file, or whose replacement value changes, is not new. `quality.private_patch_ratchet: false` turns it off and `quality.private_patch_exempt_paths` excludes paths. Both are read from the base `.hstack.yaml`, so a PR cannot relax its own gate. A consumer's existing suite keeps passing on sync: only a NEW patch is refused.

## Dangling documentation references

- **A `docs/<name>.md` citation on a governance surface resolves to a tracked file.** The surfaces are `CLAUDE.md`, `AGENTS.md`, `README.md`, the top level of `docs/` and `scripts/*.md` (`quality.doc_citation_surfaces`). Only repo-relative paths are read, with or without a `#fragment` (the file is checked, never the anchor); URLs, fenced code blocks and placeholders such as `docs/<name>.md` are ignored. Why: a rule whose cited authority does not exist is unenforceable; the author who goes looking for the exact metric finds nothing and invents one.
- **There is no allowlist.** A dangling citation is fixed (write the doc, or repoint the citation at the document that carries the statement), never registered. An allowlist is the mechanism that lets a dead authority sit green for months.
- **Enforced mechanically.** `scripts/check_doc_citations.py` runs in the CI quality job against the pull-request merge commit and in `pr-push.sh`'s static preflight, naming every dangling citation with `file:line`. `quality.doc_citations` selects the mode, read from the base `.hstack.yaml` so a PR cannot relax its own gate: `added` (default) fails a citation the PR ADDS, or leaves dangling by deleting or renaming the doc it names, and never reports existing debt, so a sync never fails on it; `full` fails every dangling citation in the tree; `off` disables the check. Byte-exact hstack renders are skipped, since a consumer cannot edit them.

## Deferral follow-ups close their tracker

- **A follow-up PR closes the tracker it resolves, or says it is only a partial.** A PR titled `Fix #<N>: ...` or `Follow-up <severity> from #<parent>` closes issue `<N>` (for a `Follow-up` title, some tracker issue other than the parent, which is a PR) with `Fixes #<N>`, or declares `Refs #<N>` plus a line `Partial: <what remains>` when the tracker must stay open. The partial is an advisory line match. Why: the stub guard refuses a bookkeeping-only diff, but a follow-up whose body forgot the keyword merges and leaves the `deferred-medium` tracker open although the fix landed, and the next session re-derives it. A follow-up of a THEME tracker (`review.medium_trackers.mode: theme`) also names the sections it fixes on a line `Sections: #<parent>, ...`, and may close the tracker once it is sealed; that merge closes it, whatever sections are left, and it is never reopened (OPERATOR RULING 2026-12-01, hstack#5572); a follow-up that leaves it open is a partial (`check_followup_closes_tracker` refuses the rest).
- **One matcher.** The title shapes are those `scripts/own_pr_review_state.py` classifies as follow-ups; the check imports that pattern.
- **Enforced mechanically.** `scripts/check_followup_closes_tracker.py` runs in the CI quality job on pull requests. It asks GitHub which issues the PR closes (GraphQL `closingIssuesReferences`, GitHub's own parse of the keywords and the sidebar links, read with the job token), so no Markdown parsing is emulated here; an API error fails the step instead of passing it, and a run with no PR number is a no-op. `quality.followup_closes_tracker: false` turns it off, read from the base `.hstack.yaml`.

## A consumer's own static gates run from the base

- **Declare a repo-specific static gate in `quality.static_gates`, never only in a script the PR can edit.** Each entry is `{name, script, args}`, with `script` a `scripts/*.py` or `scripts/*.sh` path. The CI quality job extracts the BASE parent of the merge commit (`scripts/` and `.hstack.yaml`) and runs that copy of `scripts/run_static_gates.py`, which reads the list from the base and runs the base's copy of each gate against the checked-out merge commit. Why: a gate whose script and listing come from the PR under review can be weakened (`exit 0`) or dropped by that PR. A PR that changes a gate is judged by the old one; the new one applies once it is on the base.
- **A gate is static.** It runs before the dependency install, with no token in its environment and a timeout, reading files only. A non-zero exit, a timeout, or a script the base does not carry fails `quality` and names the gate; every declared gate runs. The default is `[]`: nothing runs.

## A record file names the guard tests it owes

- **Couple a guard test to its record in `quality.record_coupled_tests`.** Some tests compare a committed record (a rendered JSON, a list, a census of a directory) with files that are mostly not Python. Under `fast_platform` no pytest lane runs on a PR, so a change to such a file merges green and the guard turns `main` red afterwards. Each coupling names its `tests` and the `inputs` that select them.
- **Enforced in the quality job.** `scripts/record_coupled_tests.py --merge-commit HEAD` runs the coupled tests of the files a PR changes, and nothing when it changes none. The list is read from the base and the head: a PR cannot drop a coupling and break its record at once. To see what a branch owes: `python3 scripts/record_coupled_tests.py --base origin/main --list`.
- **Keep it short.** At most 12 test files, stopped after 120 s. Name the exact class or test when its file also holds slow ones; a slower guard belongs in a pytest lane.

## No dead code

- **Do not comment out code, leave unused imports, or keep backwards-compatibility shims.** Delete what is not used; git history is the archive. WHY: dead code is read, maintained and mis-cited as if it ran, and a shim nobody calls keeps the old contract alive in every reviewer's head.

## Issue-disposition PRs

Agents MAY close issues and PRs (operator ruling 2026-09-11, hstack#1875): a close is terminal and manufactures nothing, so retiring a stale tracker or a redundant/superseded PR is done directly, with the reason in `--comment`. Only REOPEN stays refused by the `gh` wrapper and the PreToolUse hook, because a close-then-reopen re-fires a PR's checks and is the CI-retry treadmill `gh run rerun --job` replaces. What changes is the evidence a close needs. Plain bookkeeping (a tracker whose fix PR merged with `Fixes #N` but did not auto-close, a duplicate filed seconds apart) is closed directly. When the grounds are a CONTESTABLE claim — already fixed by work that never named the issue, obsolete, a non-defect — the agent neither asserts that in chat nor closes on its own judgement: it opens an **issue-disposition PR**, a doc-only PR whose whole diff is the written argument, and lets the agent reviewer judge it adversarially. A PASS means the argument survived review and the issue may be closed, citing the merged disposition; a FAIL means the issue stays open and the work is real. Why: "I think this is closable" is exactly the class of reasoning that looks strongest to the agent holding it, so the check has to come from somewhere else — the reviewer, not the proposer.

- **The marker is the path: `docs/dispositions/<issue-number>-<slug>.md`.** One record per PR, one issue per record. That path is what makes the class recognisable to a reader, to the reviewer, and to the merge-gate guards; a title of the shape `docs(disposition): #<issue> — <claim>` helps humans but carries no enforcement, and the title must never take the deferral-follow-up shape. Why: a single mechanical marker that lives in the diff itself cannot be forgotten, retitled away, or attached to a PR whose diff says something else.
- **The record states the issue, the claim, the evidence, and the falsifier.** Link the issue and restate in one line what it actually asks for. Name the claim explicitly: already fixed, obsolete, non-defect, or duplicate of another issue. Give evidence a reader can re-run — commit SHAs and the merged PR carrying the fix, quoted code excerpts with file and line, named tests with their observed result, command output. Close with **what would falsify the claim**: the concrete observation that would show the issue is still live. Why: an assertion with no falsifier cannot be reviewed, only believed. The restatement is checked, not taken on trust: the reviewer runner fetches the issue named by the record path (and the target of a `duplicate of #M` claim, which is read out of the `**Claim:**` field alone — a duplicate stated only in the prose is not fetched, and a `## Not claimed` line disclaiming one is correctly not a claim) and puts its real body in front of the reviewer, so a restatement that drops half the ask is a HIGH rather than an unnoticed narrowing. Restate what the issue asks for in full, and put anything you are deliberately NOT asserting under `## Not claimed`.
- **A disposition PR is strictly doc-only.** Its diff is the record plus, at most, a changelog fragment — no code, no tests, and no deletions, not even of code the disposition proves is dead. Why: one PR earns one verdict, and mixing an argument with a behaviour change means a PASS on the argument silently blesses the deletion while any finding on the deletion blocks the argument. Land the deletion as its own ordinary PR and reference it from the record.
- **A disposition proposes; the PR itself never closes the issue and never discharges a fix obligation.** The close follows the merged PASS, as its own act. A disposition record must not be the substance of a follow-up PR that exists to land a deferred review finding: an argument is not a fix, and the merge gate treats a `docs/dispositions/` path inside such a follow-up as bookkeeping rather than as the fix. If the deferred finding really is a non-defect, argue it in a disposition PR of its own. Why: without this the disposition becomes a general-purpose way to discharge obligations by arguing instead of doing.
- **Do not edit the disposed issue while its PR is open.** The clearance is bound to the issue TEXT, not to its number: the verdict comment records a sha256 over the exact issue text the reviewer was shown, and the merge gate re-fetches the issue and recomputes that digest before allowing the merge, refusing on any mismatch or unreadable issue. An edit therefore invalidates the verdict and the disposition has to be re-reviewed. Why: the issue is mutable remote state while a PASS stays attached to an unchanged PR head, so without the recomputed binding an issue could be narrowed for the review and restored afterwards under a still-green clearance.
- **What a disposition PR may NOT be used for.** Closing an issue nobody wants to work on; narrowing an issue's scope until the remainder looks resolved; standing in for a fix, a revert, or an escalation; or wrapping unrelated code changes in a doc-only framing. Why: each of those turns an adversarial check into a rubber stamp.

The record skeleton — the repository has no pull-request-template convention, so it lives here:

```text
# Disposition: #<issue> — <one-line claim>

**Issue:** <link> — <one-line restatement of what the issue asks for>
**Claim:** already fixed | obsolete | non-defect | duplicate of #<other>

## Evidence
- <merged commit SHA / PR, and the hunk in it that carries the fix>
- <file:line excerpt showing the behaviour as it stands today>
- <test name or command, and its observed result>

## What would falsify this
<the concrete observation that would show the issue is still live>

## Not claimed
<anything this record deliberately does NOT assert>
```

## Working the issue backlog

- **Verify an issue is still real before spending anything on it.** An OPEN issue is not evidence that the work is outstanding: fixes land under PR titles that never mention the issue, trackers get superseded, and nothing closes them. Search recent `origin/main` history for the subject, then re-run the issue's OWN measurement on current `main` — a commit title claiming a fix is not proof. If it no longer reproduces, the work is to record the resolution (close with evidence, or a disposition PR when the claim is contestable), not to redo it. Why: measured on a consumer, a full high-tier agent run went entirely into re-verifying an issue a PR had already shipped the day before.
- **Oldest first, and triage before dispatching fixers.** Work the backlog oldest-first, and run a cheap read-only triage pass (does it still reproduce? did something already ship it?) over a batch before handing any of it to a fix agent. Why: staleness concentrates at the old end — a consumer's sweep of 92 trackers found almost every one of the oldest already resolved, against about a quarter of the newest.
- **A PR declares FULL or PARTIAL resolution of each issue it touches, and never both.** It proves EVERY finding the issue records → `Fixes #<N>` (GitHub closes it on merge). It proves only SOME → `Partially addresses #<N> (stays open: <what is left>)`. A bare `Refs #<N>` on a PR that did fix work is neither. Why: a PR that fixes one of two findings and writes `Fixes` anyway trades a findable orphan for INVISIBLE debt — a falsely-closed tracker is worse than an open one.
- **A superseded branch must not carry a closing keyword.** When two PRs claim one issue and one is absorbed into the other, the absorbed one says `Superseded by #<other>` and references the issue without `Fixes`/`Closes`. Why: merging it would close the issue without landing the work.
- **State the relationship in your own prose.** A keyword that only appears inside a quoted review excerpt or a fenced block is not your PR's declaration; never rely on one.

## Directive registry (where `scripts/check_directives.py` is synced)

An operator directive is enforced only when something checks it. A rule that lives only as prose, or names a hook nobody verifies is still registered, stops holding without anyone noticing: the 2026-11-14 subagent rule's hook was dropped from a settings file a minute after it was registered (hstack#4276).

- **Where a directive goes.** hstack-wide directives live in the managed `scripts/directives.json`; change them through an hstack PR. A repository adds its own in `scripts/directives.local.json`, which it owns, so editing it never trips managed drift. Both files are `{"version": 1, "directives": [...]}`.
- **What an entry carries.** `id` (unique across both files), `words` (a list of the operator's verbatim quotes), `date` (ISO), `scope` (who and what it binds), an optional `ref` (the issue or ruling), and `enforcement`, a list of at least one of:
  - `{"kind": "hook", "id": "<script basename>"}`: a hook command in the rendered `.claude/settings.json` must reference that script;
  - `{"kind": "test", "node": "<path>::<name>[::<name>]"}`: the file must exist and define that function or class (checked with `ast`; no test runs);
  - `{"kind": "refusal", "script": "<path>", "exit": <code>}`: the refusing script must exist;
  - `{"kind": "board_row", "id": "<row id>"}`: reported as unverifiable (a WARN), because the check-platform board builds its row ids at run time;
  - `{"kind": "not_enforceable", "why": "<reason>"}`: an honest "nothing can check this", with the reason.
  
  An enforcement that exists only in hstack itself (its own tests) carries `"source_only": true`, and other repositories report it as SKIP.
- **An entry without a verified enforcement fails.** `python3 scripts/check_directives.py` exits 1 naming the entry and the reason when an entry has no enforcement, a hook is not registered, a test node or a refusal script is missing, or an entry is malformed; it exits 2 when a registry or the settings file does not parse. hstack runs it in its `quality` job.
- **Which model and effort each subagent launch set** is reported after the fact by `python3 scripts/claude_usage_burn.py agents --session <id>`, with `default` for a field the launch left unset.

## Guards, board rows and agent work

Eight rules from a long execution session, each with the evidence that earned it.

- **A guard condition must be satisfiable on every calendar day.** A time-based guard has to be able to clear on any day, closures and holidays included; the rule's own trigger (for example the day reset) is the proof that it can clear. Why: a latch-clear required a read of a new trading day that could not exist until the next open.
- **A board row that prescribes a deploy runs that deploy's read-only preflight first.** The row states what it prescribes only after the preflight has accepted it. Why: a deploy-lag row prescribed a roll that the contract preflight correctly refused, because the new contract version was outside the range its consumers accept.
- **Invariant over cases.** When a second review finds the same class of defect, stop adding cases and write the invariant: one proof over ALL rows. Why: a gap-ledger catch-up needed 5 review rounds, each fixing one more case of the same class.
- **Board-row design.**
  - A row's identity does not churn with its details; otherwise its age and SLA clocks reset.
  - Row state is read from the stored block, never kept in process memory.
  - A repair redoes only what failed.
  - A released or excepted item stays WARN, never PASS.

  Why: each of these was a defect found in a row that looked green while its clock, memory or repair scope was wrong.
- **Gate on the test runner's exit code or on parsed counts, never on a text match.** Why: an agent read "1 failed, 13 passed" as passing because the text contained "passed".
- **A brief for a new rule inside an existing decision path lists the earlier returns, with proof.** Earlier returns pre-empt the new rule, so the brief demands each one and the evidence it cannot fire first. Why: a rule added behind an early return never ran.
- **Stamp times from the clock** (`date`, the forge's `created_at`), never from memory. Why: times written from recall were wrong in a report.
- **Remove a merged PR's worktree at once.** Before removing an abandoned one, save its uncommitted work as a patch. Why: a local post-merge rebuild took a laptop from 25 GiB to 5 GiB free while merged worktrees sat on disk.

## Worker & process-pool isolation (where a process/worker pool is used)

- **Pool workers are pure compute.** A function dispatched to a `ProcessPoolExecutor` (or any worker pool) receives plain, pickle-safe inputs (dicts, dataframes, primitives) and returns plain outputs. Why: workers run in a separate process with no event loop and no live connections — anything else fails to pickle or corrupts shared state.
- **Workers never touch the DB or the async loop.** No ORM sessions, no network clients, no `await`, no async context inside a worker. All persistence and I/O stay in the parent async process, which fans work out and writes results back. Why: a DB handle or coroutine crossing a process boundary is either unpicklable or a silent connection leak.
- **Compute functions are pure.** Same inputs → same outputs, no hidden reads. Why: purity is what makes a function pool-safe and testable in isolation.

## Database migrations (where schema migrations are used)

- **Migrations are idempotent — but idempotency must not mask incompatible state.** A re-run is a safe no-op ONLY when the existing object already matches the expected shape. Guard re-application against a partially-migrated database, but a bare `CREATE TABLE IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS` silently skips over a pre-existing object with the WRONG type or constraints — the migration reports success while its required postcondition is still false. Verify the existing object is compatible (or converge it to the target with an explicit `ALTER`) and FAIL LOUDLY on a mismatch rather than skipping. Why: a non-idempotent step wedges the chain, but a blind `IF NOT EXISTS` is a hidden failure — it green-lights a schema that does not match what the code expects (see the fail-loud principle).
- **Check data before any destructive op.** Before `stamp`, `downgrade`, `drop`, or `truncate`, count the rows you are about to affect and confirm the target is what you think. Why: a blind stamp/downgrade on a populated database destroys real data with no undo.
- **Resolve revision collisions with a merge migration — never by editing history.** When two branches create sibling head revisions, add a merge revision that unifies them; do not rewrite down-revisions or renumber existing files. Why: editing applied history desyncs every environment that already ran the old revision.
- **Migrations run as a dedicated least-privilege migration role — not a superuser, and not the app's runtime role.** Give migrations their own role with exactly the DDL grants they need; keep the app's runtime role DML-only. Why: the migration path is the widest DDL surface in the app — running it as `postgres`/owner hides permission bugs that surface only in production, while granting that DDL to the app's runtime role widens the app's compromise surface; a dedicated migration role confines the widest privilege to the one path that needs it.

## Async ORM discipline (where an async ORM is used, e.g. SQLAlchemy 2.0 async)

- **Never touch an ORM attribute outside the session that loaded it.** Accessing an unloaded relationship or deferred column after the session closes raises `MissingGreenlet` (async) or `DetachedInstanceError`. Why: lazy loading needs the live async context; there is no greenlet to drive the implicit query once you have left it.
- **Eager-load or capture primitives before the session closes.** Use `selectinload()` / `joinedload()` for relationships you will read later, or copy the scalar fields you need into plain values while still inside the session. Why: the caller downstream of the session boundary must never depend on lazy I/O that can no longer run.

## API module layering (where FastAPI is used)

- **Separate routing, schemas, and business logic.** Recommended per-module layout: `router.py` (HTTP surface and dependency wiring), `schemas.py` (request/response models), `service.py` (business logic, DB orchestration). Why: it keeps HTTP concerns out of business logic, makes the service layer unit-testable without a client, and gives every module the same shape. This is a recommended convention, not a hard gate — existing modules vary, so apply it to new modules and when substantially reworking old ones rather than churning stable code.

## Timestamp & dataframe correctness (where pandas is used)

- **Guard tz-awareness before constructing a `pd.Timestamp`.** Never call `pd.Timestamp(value, tz=...)` when `value` may already be tz-aware (e.g. from a `TIMESTAMP WITH TIME ZONE` column) — it raises. Localize naive values, convert aware ones: `ts.tz_localize("UTC")` if `ts.tzinfo is None` else `ts.tz_convert("UTC")`. Why: mixing the two paths is a runtime crash on real DB rows that unit fixtures with naive timestamps never catch.
- **Align tz on both sides of any index op.** Every slice, comparison, or `reindex` between two timestamp objects must have both sides equally tz-aware. Why: pandas raises or silently mis-orders when comparing a naive index to an aware one.
- **Dedup before reindex.** Before `.reindex(target)` on a Series/frame whose source may contain duplicate index values (DB query results, joins), collapse duplicates first (e.g. `.groupby(level=0).last()`). Why: `reindex` against a non-unique index raises or produces a cartesian blowup.

## Runner capability labels (where self-hosted runners are used)

Every self-hosted job names at least one CAPABILITY label — one token beyond the
operating-system and architecture selectors. `runs-on: [self-hosted, macOS, ARM64]`
is refused: it tells GitHub that any idle listener will do, which is true only while
the pool is one machine. The current vocabulary is `light` for control and watchdog
jobs, `db` for anything touching Postgres or Docker, `review` for reviewer lanes, and
the repo slug for a heavy suite that must stay on a prepared host.

The rule is declared, not inferred. A guard that tried to detect heavy jobs by
looking for `pytest` or `docker` in their steps would miss any job that runs its
suite through a wrapper script — lose-it's `pytest-services` is exactly
that — and a detector that misses the job it exists to catch is worse than none,
because its green check gets read as proof.

`scripts/check_runner_capability_labels.py` enforces it; wire it into CI as a step on
an existing light job. Jobs routed through a `select-runner` output take their labels
from `ci_self_hosted_runner_labels` in `.hstack.yaml`, so setting the capability there
once fixes all of them together. A job whose `runs-on` is a `${{ }}` expression is
never approved by reading it — the guard cannot evaluate one, and every attempt to
infer a value from the parts it CAN see turned out to approve something it could not.
Name the job, or every job whose `runner` output it reads, in
`ci_runner_expression_jobs` as `<workflow-file>:<job-id>` (GitHub scopes job ids per
workflow), once a human has confirmed every value it can take carries a capability. **Add the label to the runners before the workflow**
(`gh api -X POST repos/<owner>/<repo>/actions/runners/<id>/labels -f 'labels[]=<label>'`):
extra labels never make a runner ineligible, but a job asking for a label nothing
carries sits in `queued` with no error anywhere.

## Logging for debuggability

- **Log liberally on long, sequential, or external-IO steps.** Any step that runs long, iterates, or calls out (DB query loops, external API calls, batch jobs, pipeline stages) must emit a line on entry, a line on completion with elapsed time, and one line per iteration (`item X/N: name`). Why: when a step hangs in production, the log is the only thing that says where — a silent step that "usually finishes fast" is exactly the one that strands a job with no diagnosis.
- **A UI progress label is not a backend log.** Frontend spinners and progress bars do not survive into server logs. Why: the operator debugging a stuck job reads logs, not the user's screen.
- **Problems are highly visible on every surface they affect — UI included.** A detected problem (caught exception, failed request, degraded/fallback path, partial result, stale substitute data) is logged with diagnosing context AND surfaced to the user wherever a user-facing surface exists: an explicit error state or banner in a UI, a non-zero exit code plus a stderr line in a CLI. Never map an error to an empty list, blank widget, or default value presented as if it were real data. Why: one-surface visibility is not enough — the operator debugs from logs, the user decides from the UI; a problem hidden from either one becomes a silent wrong decision or an undiagnosable report.
- **Prefer structured over bare-string logs.** `logger.info("stage=%s item=%s elapsed=%.2fs", ...)` beats a prose sentence. Why: structured fields are greppable and dashboardable; prose is not.

## Independent service isolation (where satellite/sidecar services exist)

- **A satellite service ships its own Dockerfile and minimal deps.** A scheduler, worker, or sidecar gets its own image with only the packages it needs — not the full backend dependency set. Why: a lean, independent image builds faster, has a smaller attack surface, and cannot drift into implicitly depending on the backend's runtime.
- **Zero imports from the main backend.** The satellite must not import backend application modules; shared logic goes through a published contract (a shared package, an API, or the DB), not a direct import. Why: a cross-service import couples deploy cycles and lets the sidecar break when unrelated backend internals change.
- **Scoped, least-privilege DB grant.** Give the service a dedicated DB role with exactly the grants it needs (e.g. `SELECT` + `INSERT` on the one table it writes), not the app's full role. Why: a compromised or buggy sidecar can then only touch its own slice, not the whole schema.

## Frontend structure (where a frontend is used)

These are structural rules, independent of the styling approach (Tailwind, CSS variables, or otherwise).

- **Reusable UI in `components/`; page-scoped UI under `pages/<page>/`.** A component used by more than one page is shared; a piece specific to one page lives beside that page. Why: it keeps the shared surface small and deliberate, and stops page-specific code from leaking into the common namespace.
- **All API calls go through typed client wrappers — never raw `fetch()` in components.** Route every request through a typed function in the API layer. Why: raw `fetch` scattered in components loses the request/response types, duplicates error handling, and makes the backend contract impossible to change safely.
- **Server data uses a server-state library; local state is for UI only.** Server-derived data belongs in a server-state manager (e.g. React Query / TanStack Query); component local state holds only ephemeral UI concerns. Why: hand-rolling caching, refetching, and invalidation in local state reinvents the library badly and desyncs the UI from the server.
- **Co-locate tests with the code they cover.** A component's test sits next to it. Why: co-located tests move, rename, and delete with the code, so coverage does not rot.

## Excluding canonical files (`sync_exclude`)

A consumer that keeps its own copy of a canonical file lists it under `sync_exclude` in `.hstack.yaml`, and `hstack sync` stops rendering it. An entry takes one of three shapes:

- **An exact path**, target-relative (`.claude/commands/foo.md`) or source-relative (`claude/commands/foo.md`). It excludes that one file.
- **A directory, spelled `<dir>/**`** (hstack#4418), for example `scripts/check_platform/**`. It excludes every file whose target-relative or source-relative path lies under `<dir>/`, including files a later hstack release adds there. This is the only directory spelling: a trailing `<dir>/`, a `*` or `?` inside a segment and a `[...]` class are refused when the config loads, naming the entry.
- **A negated exact path, `!<path>`**, keeps one file synced under a `<dir>/**` entry, for example `scripts/check_platform/**` plus `!scripts/check_platform/reviews_listing.py`. A path is excluded when some non-negated entry covers it and no negated entry names it, so a negation always wins over a directory entry, and a file a later release adds under the directory stays excluded. Write it in the same target or source form as the directory entry. `!<dir>/**`, a glob, an empty, rooted or trailing-`/` path, a negation of a path that is also an exact entry (a contradiction, also refused at sync when the two name the same template in its source and target forms) and a negation no directory entry covers (dead) are refused when the config loads, naming the entry. A config with no `!` entry behaves exactly as before.

An exact or directory entry, or a negation, that matches no template fails the sync, so a typo never passes as an exclusion. The resolved `.hstack-sync-excludes.json` that sync writes for the drift guard lists the concrete paths each entry excluded, never the entry itself. `hstack sync --prune-retired` never removes a retired file that a non-negated entry covers, exact or directory, unless a negation names that file or a template source that rendered it: a negation overrides the directory protection for both the target and its historical sources, so the negated file is managed and prune may remove it once retired. A source-form entry covers every file a template under it renders now or rendered at any past commit, read from hstack's history, so `agent-safety/**` keeps the retired files of a group that renders at the repository root.

A rendered companion config follows its readers out (hstack#4419). Some JSON configs are rendered for one loader script to read (`scripts/deploy_evidence_config.json` for `scripts/deploy_evidence_config.py`, the board's `scripts/check_platform/config.json`, the two `scripts/lib/*_config.json` of `linux-runners`; the table is `COMPANION_CONFIG_READERS` in `src/hstack/sync_companions.py`). When `sync_exclude` removes every reader of one, sync excludes the config too and prints one line naming it and the entries that caused it; the resolved `.hstack-sync-excludes.json` lists it. A config with a reader still synced is unchanged. A consumer whose own copy of the reader still reads the rendered config can no longer keep receiving it while the canonical reader is excluded.

A rendered Python file that does not fit your kept copy is named at every sync (hstack#6252). Canonical may give an excluded file a new name or a new keyword, and render a caller that uses it; your copy has neither, so the caller fails at import or at the call. `hstack sync` reads the syntax trees of both (it never imports or runs your code) and prints one `WARN sync_exclude interface:` line per rendered file and excluded file, with each missing name or refused argument and its line. It also names an excluded file that a rendered file imports and your repository does not have, and what it could not check: a file that does not parse, or a name absent from a copy that uses a star import, a module `__getattr__`, `globals()`, `exec()` or `sys.modules[__name__]`.

- **Default: warn and continue.** `hstack sync --strict-excluded-interface` refuses with exit 1 before it writes anything, for a misfit or an unchecked file; with `--dry-run` it is a read-only check.
- **Fix it** by porting the name or argument into your copy, or by excluding the caller too.
- **Not covered:** shell scripts that call an excluded file (sync only warns, by a text heuristic, about a `--option` whose name is nowhere in your copy; a missing subcommand, environment variable, exit code or side effect goes unseen), Python embedded in a shell script, a module loaded by path, attributes and methods of your copy's classes and objects, and a changed behaviour behind an unchanged interface.

## Handing a file over to hstack (`sync.adopt`)

`hstack sync` refuses to overwrite a file that exists in your repository and that it never wrote ("target exists but was never synced by hstack"): your copy may hold work the canonical one lacks. The refusal names the template the file comes from. You then choose, per file: keep your copy with `sync_exclude`, or hand it over (hstack#6251):

```yaml
sync:
  adopt:
    - scripts/foo.py
```

`hstack sync --adopt scripts/foo.py` (repeatable) does the same for one run, with nothing to clean up in the config afterwards.

- **What the sync does with a listed file:** it prints the unified diff of what your copy loses, keeps the prior file as `<path>.superseded`, writes the canonical copy and records its hash in `.hstack-rendered-hashes.json`. From then on it is a managed file: `check_managed_drift.sh` flags a later edit. Port what you still need, then delete the `.superseded` file before you commit. `--dry-run` prints the same diff and writes nothing.
- **One unlisted collision still stops the whole sync,** and nothing is written, the listed files included.
- **After the adoption the entry does nothing,** also when you later turn the file's template group off: the sync says so and that you can drop the entry. It never adopts an edit made since the last sync: that is drift, refused as before. Drop the entry soon: after a release retires the file and a sync has dropped it from the ledger, an entry left behind matches no template and is refused.
- **An entry is one exact target path,** as it is in your repository. A path `sync_exclude` also covers is always refused, naming both. For a file it has not written yet, the sync also refuses, by name and before it writes anything: a path no template renders (a typo, a glob, a directory), a file whose template group or config gate is off, a symlink or a path under one, and a file that carries only a managed block (`CLAUDE.md`, `AGENTS.md`, `HLLM.md`).
- **To decide which files to hand over,** `hstack sync --adopt-report` lists every such collision with the share of lines the two copies have in common, most similar first, and whether each is eligible for adoption with this config and these flags or blocks the sync. It writes nothing.

## Removing departed managed files (`hstack sync --remove-departed`)

A file `hstack sync` rendered once can leave the sync plan four ways: it is listed in `sync_exclude`, its template group is turned off, its config gate is turned off, or the pinned hstack release stops shipping its template. A **retired** template (the last way) is deleted at that sync when it is unedited, with no flag (hstack#4389); sync lists it in its summary, and a retired file that no longer matches the ledger's last recorded hash is kept and reported as `retired but modified locally`: decide by hand. The other three kinds are the consumer's choice: sync **deletes none of them** by default, names each one (`LEFT THE SYNC PLAN`) and leaves the file on disk. Why: a disabled script may still be invoked by a scheduler (cron, launchd, a CI workflow), so that removal has to be asked for.

- **Opt in per run with `hstack sync --remove-departed`** for the excluded, group-off and gate-off kinds (default off). With the flag, a departed file is removed **only when its on-disk bytes still hash to the ledger's recorded value** — unedited managed output — and its `.hstack-rendered-hashes.json` entry is dropped in the same render, including a disabled group's otherwise-kept history entry. Each removal line names the file, why it departed, and that a scheduler may still invoke it.
- **An edited file is kept**, and the run says so (`--remove-departed KEPT <path>`: edited since the last render, treated as your overlay). A symlink or undecodable file counts as edited. The decision is made from the recorded hash, never from the catalogue path alone.
- **Land it as a sync PR.** `check_managed_drift.sh` accepts the removal only under the version-bump / sync-PR exemption, and only in exactly this shape: the file is deleted at head, its ledger entry is dropped, and its merge-base bytes equal the merge-base ledger hash. Every other deletion of a managed file is still refused — a hand deletion outside a sync PR, or dropping a disabled-group entry whose file is kept or was edited at the merge base.
- **Before running it, check callers.** `--dry-run --remove-departed` lists `WOULD REMOVE` lines without touching the disk or the ledger; grep schedulers and workflows for each named path first.
- **A retired workflow is named in the sync PR's body.** For each retired file under `.github/workflows/`, the sync that writes prints a line starting `- Retired by hstack:` with the path, what it did to the file and the changelog release that records the retirement. Copy it unchanged into the PR body: Agent Review reads it there together with the dropped ledger entry. Change no other `.hstack.yaml` setting in that PR than `hstack_version`: a setting can turn a workflow off too, so with another change in the diff the deletion is reviewed as your own. A dry run does not print it, and a later sync has no record left to print it from. `--prune-retired --apply` prints the same line for each workflow it deletes; no ledger entry proves that one, so Agent Review still reviews the deletion, with the reason in view.

## Pruning the files hstack retired earlier (`hstack sync --prune-retired`)

Syncs before hstack#4389 dropped a retired file from the ledger and left it on disk, so it is in no ledger any more. `hstack sync --prune-retired` finds those leftovers and **replaces the sync**: it renders and writes nothing else. Run it after the normal sync, in the same PR.

- **The retired set** is every consumer path hstack shipped at some commit of any ref (`git log --all` over `templates/` and `scripts/` of an hstack checkout, mapped to the path each renders to) and ships nothing for at the checkout's `HEAD`: the set `check-platform consumers` reports on the pin row. The checkout is the one the CLI runs from; `--hstack-source <path>` names another full clone.
- **A file is removed only when all hold:** it is retired, tracked by the consumer's git, absent from `.hstack-rendered-hashes.json`, not a `sync_exclude` path (config entry or the resolved `.hstack-sync-excludes.json`), contained in the repository, clean in the working tree, and **every commit that touched it is a sync commit**: a subject starting `chore: hstack sync`, `chore: sync hstack` or `Sync HStack` (the sync PR titles `guarded-gh-pr-merge.sh` recognises; a squash adds ` (#N)`), or a commit carrying an `hstack-sync:` trailer. `git log -- <path>` is the test.
- **Everything else is kept and named** (`KEPT <path>: edited outside a sync commit (<sha> <subject>); decide by hand`).
- **It is a dry run unless `--apply` is given**: it prints `WOULD REMOVE` / `KEPT` lines and a total. `--dry-run` forces the dry run even with `--apply`. Apply it inside the consumer's sync PR; deleting a path that is in no ledger is not a managed-file deletion, so `check_managed_drift.sh` has nothing to refuse.
