# CI Optimization

Canonical methodology for making CI fast without making it lie. Prose only — this doc names no triggers, runner labels, job names, or fleet machines, because those are per-consumer and one consumer's config is another's regression. State techniques; let each repo encode them.

This pairs with the audit-first `accelerate-ci` skill: **measure on the real runner before and after every change.** Past optimization attempts in these repos produced counter-intuitive regressions — more parallel workers ran *slower*, and narrowing a cache key silently broke tests. Theory diverges from reality here; wall-clock on the actual runner is the only evidence that counts.

## Two Environments, Measured Separately

- **Optimize LOCAL and HOSTED CI as separate problems.** A local gate runs on a beefy persistent multi-core box; hosted CI runs on ephemeral low-core VMs. *Why:* an optimization that helps one commonly hurts the other (container reuse and full-core saturation win locally; cache-hit rate and setup overhead dominate hosted) — never assume transferability, benchmark each on its own runner.
- **A win is a measured wall-clock delta, not an argument.** Compare real before/after times on the runner that will execute it. *Why:* the worker-count regression (oversubscription made a nominally-parallel job slower) looked correct on paper and lost time in production.

## Hosted (Ephemeral, Low-Core) Layout

- **Prefer splitting work into separate JOBS over cramming parallel lanes into one runner.** On a low-core VM, N in-process lanes fight over the same few cores. *Why:* each job gets its own VM with dedicated cores, so independent work actually runs in parallel instead of context-switching.
- **Wire a fail-fast DAG: cheap sub-60s lint/type jobs gate the expensive test jobs.** Make the slow jobs depend on the fast ones. *Why:* a lint or type failure then cancels the pytest fleet immediately instead of paying for a full test run that was doomed from the first file.
- **Shallow-clone by default; fetch only the refs a job actually reads.** Depth 1 for lint/type-check; a changed-files diff additionally needs the base ref, so fetch it shallow too (depth-1 of the base) rather than deepening to full history; request full history solely for jobs that walk commits or compute a merge-base a shallow base ref cannot satisfy. *Why:* most jobs need only the working tree or the two diff endpoints, so a full clone is pure setup tax — but a depth-1 clone that omits the base ref silently breaks changed-path selection, turning a speed tweak into a correctness bug.
- **Prefer `uv` over `pip` for Python installs where Python is used.** *Why:* it is 10–50x faster than pip on a cache miss, which shrinks the worst-case setup cost that dominates ephemeral-VM runs.

## Runner Priority on a Shared Self-Hosted Pool

- **Capacity priority is: the merge-gate agent review, then the static quality gate, then the targeted test lane where one exists, then everything else.** Everything else is the full test suite, main-branch verification, watchdogs, janitors, cancellers, publishing, and agent fix-up sessions. *Why:* the review is the check a human is waiting on, and the quality gate (lint, type-check, fragment-shape checks) is the gate that is never waived at merge. If either one waits behind advisory, test or maintenance work, every PR on the board waits with it.
- **Express the order as ROUTING, because GitHub Actions has no job priority.** A queued job goes to ANY idle listener whose labels match, first come first served. The only lever is which pool a job asks for. So the review and the quality gate each ask for a pool that no lower-priority job can ask for. The quality gate shares only with the review, never with the heavy test pool, and maintenance jobs ask for a general control pool instead of the heavy listener. Pin the routing with a test that reads every workflow, so a new job cannot drift into a protected pool by copy-paste.
- **Keep the static quality gate SEPARATE from the test suite: separate jobs and separate pools.** The quality gate runs no test process, with one bounded exception: the guard tests coupled to the record files a PR changes (`quality.record_coupled_tests`, at most 12 test files and 120 s; none by default). It needs a few hundred MB and seconds of CPU, so it fits the reviewer's pool. The suite needs the heavy host and its semaphore. *Why:* while they were one job, the never-waived gate could not start until a heavy slot freed up, and a lint result waited behind a 35-minute test run.
- **Heavy work never moves to a lighter pool to make room.** A job that runs the test suite (directly, or through an agent session that runs the local gate) stays on the heavy pool even though it is in the lowest tier. Lighter listeners may be laptops or small VPSs. A suite that lands there fails, or starves the review, which is worse than waiting.
- **A pool is a set of LABELS, and a label a runner carries lets in every job that asks for it.** If the reviewer's listeners also carry the general control label, control jobs can land there and hold the review and the quality gate up. Register the review listeners WITHOUT the control label, and pin with a test that no other job's label set fits a review listener. Pin in the same test that every job still fits SOME registered listener, so the isolation cannot starve a job. Removing a label only shrinks each job's candidate set, so first check that every job asking for the removed label keeps an online listener. Changing registrations is an operator action; say which one the routing still needs.

## Per-Merge Gate vs Cadence

- **The static quality gate runs on every head; under the base `merge.gate: checks` it is REQUIRED and NEVER waived.** Under the default `merge.gate: review_and_no_conflict` (hstack#6696) a green review plus no conflict merges, and a red `quality` is fixed after the merge; the rest of this bullet describes `checks`. It covers lint, type-check and fragment-shape checks, and the only tests it runs are those record-coupled guards. It must be COMPLETED+SUCCESS on the exact head, whatever the route. A focus-review window, a finding deferral, an exemption knob and a presence opt-out cannot clear it. It is not shed under the fast_platform rule, and it is not skipped on a docs-only diff. *Why:* it is cheap, it is deterministic, and its failures are always real. Waiving it saves minutes and lets a broken type or a malformed fragment reach the default branch.
- **The FULL test suite is ADVISORY per merge and runs on a CADENCE.** Its row never refuses a merge in any state. What replaces the per-merge obligation is ONE freshness signal: the default branch carries a green full run within a declared window: 192 h in the fleet, 7 days + 1 day grace (the reference consumer's OPERATOR RULING 2026-11-12 "Weekly, 8-day proof", the canonical default since 2026-11-14; `main_ci.verdict_window_hours` for the watchdog, `deploy_evidence.proof_ttl_hours` for deploys). That signal comes from a scheduled full run (weekly, `main_ci.full_schedule_cron`, Monday 02:23 UTC; the day of grace leaves time to fix a red inside the window) and a watchdog. A shard's green run stays a proof until the window expires, whatever test files were edited since (OPERATOR RULING 2026-11-13 "Valid until expiry"); a gap is closed by dispatching that shard. The accepted cost: a test broken by another file's change can stay hidden up to a week. A repository pins the former rule with `72` and a daily cron. The watchdog keeps one rolling alert with two states. RED means the newest decided run failed, and it outranks an older green. UNVERIFIED means no green run exists inside the window. *Why:* on a shared self-hosted pool the full suite is the lane that queues and flakes. Gating every merge on it cost hours per PR and bought little the cadence does not also catch.
- **For the advisory full-suite policy, land the cadence BEFORE relaxing the gate.** First the scheduled producer and the watchdog go live on the default branch. Only then does the full suite become advisory. In between, a repository would have no scheduled test signal. The default-on fast-platform rule is a separate policy: per the DECIDED comment on #4228 it also applies without cadence, with tests running through Main CI after merge.
- **The required aggregate never WAITS on an advisory lane.** Not failing on an advisory result is not enough: if the aggregate lists the advisory suite as a dependency, a suite queued for hours on the heavy pool still holds every merge on its schedule. Leave the advisory lane out of the aggregate's dependencies entirely; its own check row carries its outcome.
- **Advisory is not ignored.** An advisory red stays visible on its own check row and is named by the merge gate, and it is still a real failure to fix. It will red the scheduled run.
- **Keep a failing advisory lane from cancelling the required one.** A fail-fast "cancel the whole run on failure" step in the advisory suite would restamp the quality gate as cancelled, which refuses the merge through the back door. Advisory lanes carry no such step.
- **A TARGETED test selection is different from the full suite.** Some repositories derive a run of only the tests the changed files affect. In the fleet it is ADVISORY per merge like the full suite (operator ruling 2026-09-26: the merge gate is a green review + a non-conflicted head), but it keeps a higher capacity priority than the full suite, and under the base fast_platform rule it is SHED. SHED means it never runs, not that it runs and gets waived. *Why:* a targeted run is fast and aimed at the change, so it is the earliest test signal a PR gets. A focus window exists to give the review the pool, and a targeted run queued inside it defeats that.
- **A repository that makes its targeted lane REQUIRED declares it as a FOCUS-SHED check, and proves its skips.** The merge gate knob for "required, except shed under the base fast_platform rule" is `merge_gate.focus_shed_checks`, distinct from never-waived (which the rule cannot waive) and advisory (which never refuses); it is empty by default. A shed lane never runs, so the gate re-derives the base rule itself rather than waiting for a row. With the rule off, a SKIPPED row is green ONLY when the selector published its own "nothing selected" verdict (an annotation the gate reads), because a skip from a shed graph or a crashed selector looks identical in the check rollup. *Why:* "skipped" is the one conclusion three different causes share, and only one of them means nothing needed testing.
- **The selector fails loud and falls back to the full suite only for what it cannot map.** An unreadable diff, a path under no declared class, or a diff the checkout contradicts refuses (the lane cannot be judged). A change every test depends on without naming it (the test configuration, the package's shared fixtures, the selector itself) runs the full suite and says which file forced it. "Run nothing" is never a fall-back; it is a stated verdict with every changed path listed. *Why:* a selector that silently narrows on an error is a false green with a green check mark.
- **Order the targeted lane ahead of the full suite on a shared pool.** When both ask for the same heavy runners, make the full suite depend on the targeted lane (without reading its result), so every queued targeted run is served first. *Why:* a pool serves first-queued first; order is the only priority a hosted scheduler offers.
- **Declare the policy where the merge gate reads it, on the BASE branch.** The gate reads the names of advisory rows and never-waived rows from the base branch's configuration, never from the PR's own diff. A PR must not be able to make its own failing lane advisory.

## Shard Bound

- **Every deploy-candidate test shard finishes in under 10 minutes of JOB wall on the reference runner.** The bound is on the whole job, setup included (checkout, image, services, migrations, template, teardown), and 10 minutes itself breaks it. A job on a different class of runner is not evidence for a runner of the reference class.
- **Remedy ladder, in order:** (1) re-harvest durations and add shards, with the shard count derived from the measured durations rather than hand-set; (2) split the offending test file deterministically; (3) shrink the data fixtures. *Why:* adding shards is the cheapest fix and does not change what is tested; shrinking fixtures changes the data under test and goes last.
- **Forbidden:** skipping or xfail-ing a test, weakening an assertion, sharing one database across shards, raising the bound, or admitting a debt entry for a new offender. A debt ledger, where one exists, only shrinks. *Why:* each of these makes the shard fast by making the suite prove less.
- **Check it on a schedule, not only per PR.** Read the week's real shard walls from the default branch and keep one rolling finding for any shard over the bound or not measured; an unreadable source fails the check instead of reading as zero.

## Caching

- **Cache everything cacheable, keyed on lockfile hashes.** Dependency virtualenvs, node_modules, type-checker caches, dependency-download caches — all of it. *Why:* a cache miss on a dependency install costs 60–90s; a hit costs under 5s, and setup is the largest controllable slice of a hosted run.
- **Understand a cache key's blast radius before changing any hashed input.** Enumerate every file folded into the key and what a mass miss triggers. *Why:* on shared self-hosted runners, invalidating a shared key makes every concurrent shard re-run the full setup/seed pipeline at once — where that pipeline hits a shared database, the concurrent re-seeds can exhaust connections and produce a deterministic outage, not a transient flake.
- **Keep the image/runtime identity IN the cache key — as a stable token you re-stamp on every runtime change.** A cache built for one runtime must never be restored for another, so the key MUST reflect image/toolchain identity: dropping it (pinning the digest only in a CI-only file *outside* the key) lets a runtime change silently restore a stale, ABI-incompatible cache and test the wrong environment. But a raw digest churns the key on every no-op rebuild, and an upstream mutable tag (`:latest`, a floating minor) can change ABI-relevant libraries underneath you without changing the key — either way the key lies. Use an identifier YOU control and bump on any base-image or toolchain change: an immutable digest pin, or a version tag you treat as immutable and re-stamp on ABI-affecting bumps; and scope image-dependent caches separately from image-independent ones so a runtime bump invalidates only what it must. *Why:* the key must be stable across no-op rebuilds AND change whenever the runtime does — a self-controlled, re-stamped identity delivers both, while a raw digest busts constantly and a floating upstream tag silently reuses an incompatible cache.

## Test Selection & Distribution

- **Select lanes/tests by changed paths, with a full-suite escape hatch for shared/core changes.** Map path globs to the test lanes they affect; a touch to shared or core code forces the full suite. *Why:* most PRs touch one area, so running only its tests is the common-case speedup — but a change to shared code can break anything, so it must fall back to everything. Keep the path→lane MAP per-consumer; it encodes that repo's layout.
- **Distribute tests by work-stealing, and shard IO-bound tests apart from CPU-bound ones.** Let idle workers steal from a shared queue; keep database/IO-heavy tests on a different shard from CPU-bound unit tests. *Why:* work-stealing beats static splits when test durations are uneven, and mixing IO-bound with CPU-bound work on one shard leaves cores idle during IO waits.

## Observability

- **Emit heartbeat/progress logging in every long-running job.** Log entry, per-iteration progress (`step X/N`), and completion-with-elapsed for any lengthy or external-IO stage. *Why:* without a heartbeat, a stalled job is indistinguishable from a slow one, and a hung CI run is invisible until it hits the wall-clock timeout — the log is the only thing that says *where* it stopped.

## Self-Hosted Runner Hazards

- **Self-hosted runners carry stale state across runs; local-green does not imply CI-green.** Persistent template databases, caches, and workspaces survive between jobs on a reused machine. *Why:* a suite that passes on a clean local box can fail on a runner whose prior state is subtly wrong — the difference is state, not code.
- **Treat idempotent "redundant"-looking safety nets as load-bearing; do not prune them as cleanup.** Ensure-types, re-create-all, and similar defensive re-establishments look duplicative of setup that already ran. *Why:* on self-hosted runners with stale persisted state they are exactly what catches a missing table or type; removing them passes locally and fails only in CI, which is the most expensive place to discover it.

## Python test roots for impact lanes

`repo.python_package_root` declares the import root. `repo.python_test_roots`
declares the test directories the reverse-import selector recognizes. For a
backend layout:

```yaml
repo:
  python_package_root: backend
  python_test_roots: [backend/tests, host-tests]
ci_lanes:
  - name: unit
    paths: ['backend/**']
    impact: true
```

The canonical selector receives each directory through its existing repeated
`--test-root` argument. Roots are safe repo-relative paths; an empty list,
parent/absolute path, or normalized duplicate is refused at sync time. Omitting
the declaration retains `tests` and the existing default render. Import/parse
uncertainty still selects `FULL_SHARDS`. These roots configure impact selection;
they do not create lane jobs or change the command the quality gate executes.

## Fast platform rule

Set the top-level `.hstack.yaml` key `fast_platform: true` in a reviewed PR.
It is a boolean, defaults to `true`, and rejects strings, numbers and null.
While on, PR test lanes are not run per PR; merges require Agent Review and
all `merge_gate.never_waived_checks` (including `quality`). The existing review,
label, stub, disposition and drift guards still apply. Deploy proofs use the
per-shard TTL rule and retain exact-SHA quality.

Merge gates and PR CI read the BASE branch's config, so a PR cannot turn the
rule on for itself. Set it to `false` in a one-line PR to turn it off for the
next runs and merges. An open PR gets its lanes on its next push or run.
Already-merged PRs owe no tests; no deferred status, restoration or owner is
created by this rule. See [fast-platform-rule.md](fast-platform-rule.md).
