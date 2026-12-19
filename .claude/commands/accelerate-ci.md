---
name: accelerate-ci
description: "CI performance work — enforces an audit-first workflow. Past CI optimization attempts across these repos produced counter-intuitive regressions: more parallel test workers ran SLOWER, and narrowing a cache key silently broke tests. Use when the user says 'accelerate CI', 'CI is slow', 'speed up CI', or asks to optimize anything under .github/workflows/."
aliases: ["accel-ci", "ci-accel"]
---

# Accelerate CI — audit-first CI performance work

CI optimization has a track record of theory diverging from reality. Changes that *looked* obviously good have shipped 2x slowdowns and silent test breakage. This skill enforces the only workflow that has held up: **read the audit, measure production, change one thing, verify on real CI, write down the result.**

Speed is not the only goal. The self-hosted runners are shared across every repo, so a change that makes one repo's CI faster while making the shared Mac slower for every other repo is a net regression. Optimise the whole pool, not one job.

## Step 0 — Read the repo's CI audit (mandatory, non-skippable)

Before reading workflow YAML, before grepping, before forming a hypothesis:

1. Read `docs/ci_optimization_audit.md`. It holds the measured baseline, every change tried, and — most importantly — the **"Dropped during review"** list: ideas that were tried and measured to fail. Those are landmines.
2. Read the **pending fragments** too — entries merged as a fragment but not yet folded into the document. An entry there is exactly as binding as one in the document; skipping them is how a landmine gets re-litigated. If `scripts/ci_audit_fragments.py` is present, run `python3 scripts/ci_audit_fragments.py --list`, which prints every pending entry in full. Otherwise this repo syncs the skill without the `scripts` template group, so read the fragment files directly: `cat docs/ci_optimization_audit.d/*.md` (an absent or empty directory means no pending entries). The step is mandatory either way — only the mechanism is optional.
3. If neither exists, this is the repo's first acceleration pass. Create the document from the skeleton in the Appendix; you will populate the baseline in Step 1.
4. If your idea matches anything in the "Dropped" list — in the document or in a pending fragment — STOP. Explain precisely why your variant differs, or pick another idea. Re-litigating an already-rejected change is the single most common failure mode here.

## Step 1 — Model the critical path, then measure production

CI is a DAG, not a flat list of bottlenecks. A change only moves `commit→green` if it shortens the **critical path** — the longest chain of dependent jobs from trigger to the final aggregate. Halving a lane that finishes minutes before the run ends saves ZERO `commit→green`; spending a PR on it is the second most common failure mode after re-litigating a landmine.

- **Write the formula down before anything else**, from a real run's job start/finish times: e.g. `commit→green ≈ <setup job> (when its cache MISSES) + <slowest shard of the gated lane> + <aggregate job>`. Name which lanes run INSIDE another job's window and finish early — those are off the path.
- **For every candidate change, state whether it is on or off the critical path TODAY**, and if off, the threshold at which it becomes on-path ("becomes the #1 bottleneck once the setup+shard chain drops below ~120s"). Never claim a `commit→green` saving for an off-path change; its only value is pool time freed for other jobs, and it must be stated as that.

A CI performance claim must be backed by **real CI run timings** — never local timing, never a single run.

- If `scripts/ci-timings.sh` is present, run it: `bash scripts/ci-timings.sh --workflow <ci-workflow> --limit 10`. It prints per-job median wall time across recent runs.
- Otherwise pull timings directly:
  ```
  gh run list --workflow <ci-workflow> --limit 10 --json databaseId,status,conclusion,createdAt,updatedAt
  gh api repos/{owner}/{repo}/actions/runs/<run_id>/jobs \
    --jq '.jobs[] | {name, steps: [.steps[] | {n:.name, s:.started_at, e:.completed_at}]}'
  ```
- The slowest ON-PATH job/step across the medians is your target. Targeted runs (PRs that touch only docs or a couple of files) skip the slow lanes and are irrelevant — measure against main-branch CI or a PR that forces the full lanes.
- **Classify the cache HIT/MISS rate before estimating any cache-gated saving.** A cached setup step (a seeded database, a built image, a dependency install) is not a constant cost — it is paid only on a MISS, and a key that hashes a broadly-edited tree can MISS on most runs (measured on one consumer: ~80% of main runs and ~82% of PR runs). Classify the last ~15 runs from the setup job's own step conclusions and durations (a HIT skips the build step and finishes in seconds; a MISS runs it), then **scale every saving by the MISS rate**: cutting a 100s build that fires on a third of runs saves ~33s per run in expectation, not 100s.
- Pin the `gh` token for the repo's account before pulling timings (`GH_TOKEN="$(gh auth token --user <login>)" && [ -n "$GH_TOKEN" ] && export GH_TOKEN`, failing loud otherwise — see `docs/git-workflow.md`), and never `2>/dev/null` a timing or log fetch: an unavailable run must surface gh's own error, not an empty grep that reads as "no data".

## Step 2 — Universal landmines (true for every repo on the shared runner pool)

These are not generic advice. They are measured facts about this specific infrastructure.

1. **The self-hosted runners are LaunchAgents on a small number of shared Macs — often one.** Every repo competes for the same physical cores. Adding runner *slots* does not add CPU; when the Mac is saturated (observed load has sat several times over the core count) more slots just deepen oversubscription.
2. **More parallel test workers can REGRESS wallclock.** Measured: a test lane went from 190s to 275s when xdist workers were raised from 4 to 12. `pytest -n auto` claims every core and starves co-tenant jobs. Never change a worker count without a fresh measurement at multiple values and a published delta.
3. **Single runs and local timing lie.** On a shared runner, contention swings the same job's wallclock 2-3x. A sweep of N configs run back-to-back samples N *different* load levels — you measure load, not your variable. Interleave configs and compare medians of repeated samples.
4. **The real win is usually removing wasted work or serializing a contended resource — not adding parallelism.** Caching dependencies, not rebuilding a venv every run, not re-restoring an identical fixture per shard, funnelling a cascading resource through one job. Reach for those before reaching for more lanes.
5. **A concurrency group capped to one job is often a deliberate OOM guard.** Two heavy jobs on one Mac can SIGKILL each other. Read why the cap exists before widening it.
6. **Narrowing a cache key by EXCLUDING a path is a landmine; ALLOWLISTING a proven closure is the safe variant.** Dropping a broadly-edited tree from a cache key without proving what the cached artifact actually depends on serves a stale artifact, and the tests then silently run against the wrong fixture. The safe variant keys on the *proven content closure* — every file the artifact's build reads, including the code whose OUTPUT is baked into it — and ships only WITH (a) a byte-diff of the artifact built under the old wide key vs the new closure key on a sample of recent commits that the new key would treat as a HIT (they must be identical), and (b) a static guard test asserting the build's full transitive import/read set stays inside the keyed paths, so a future out-of-closure dependency fails loud instead of serving a stale cache.

## Step 3 — Change one thing, measure, iterate

Multi-change PRs mask which change caused a regression. For each candidate:

1. **Hypothesis**: "This saves X on the Y segment because Z — and Y is {on / off} the critical path today."
2. **Local check**: run the affected lane locally; confirm it still passes and the runtime moved the way you expected — be honest if it did not.
3. **Push** to a branch that forces the full/slow lanes to fire (touch a core file if a lane selector would otherwise skip them).
4. **Compare medians** of the last N runs against M new runs. A single before/after pair is not evidence.
5. If the measurement matches the hypothesis, merge. If it does not, revert and record why.

**Same-segment masking rule.** Two changes that touch the SAME critical-path segment (e.g. rebalancing shard assignment and cutting per-test setup both hit the slowest shard) WILL mask each other, even in separate PRs landed close together. Land them in separate measurement windows and measure the segment's wall time after each. Where a change forces a one-off resync (a bumped duration-cache version, a cold cache), discard the first run after it and measure from the second.

## Step 4 — Update the audit after every change

**Never edit `docs/ci_optimization_audit.md` directly.** Every CI PR used to append to the same sections of that one file, so any two in-flight CI PRs collided on the same line range. Drop **one fragment file per entry** instead — the same structure as `changelog.d/` and `coordination/current_actions.d/`:

```
docs/ci_optimization_audit.d/<pr-number>-<topic>.<section>.md
```

| `<section>` | Use it for | Body shape |
|---|---|---|
| `tried` | a change you measured (kept or reverted) | a `### <date> - <change>` block |
| `dropped` | an idea rejected during review — the landmine list | markdown table row(s) |
| `bottleneck` | a newly identified or re-classified constraint | markdown table row(s) |
| `finding` | a standalone investigation or fresh measurement pass | a self-contained `## ` section |

Record the change (link the PR), old vs new measured median with run IDs, and anything dropped during review with the measured reason. `python3 scripts/ci_audit_fragments.py --check` runs in CI and rejects a typoed section or a body whose shape would corrupt the section it lands in; `--collect` folds the fragments into the document later.

The audit is the contract between past-you and future-you. An idea not written down as "tried, failed because Y" will be tried again.

## State the honest ceiling up front

Before promising a number, compute what the safe tranche can actually reach: sum the on-path savings (scaled by the MISS rate), and name the floor the tranche cannot cross — usually runner capacity (N shards contending on one physical host are contention-bound, and rebalancing them does not beat the floor) or a structural rewrite nobody has scoped. Say "the safe changes take the critical path from ~X to ~Y; below Z needs <more runners / the named rewrite>" in the plan, not after the fourth PR misses the target.

## What this skill does NOT do

- Change test worker counts without a fresh multi-value measurement and a published delta (Step 2 #2).
- Widen a concurrency cap without understanding the OOM history behind it (Step 2 #5).
- Narrow a cache key by excluding a path — only an allowlisted proven closure WITH the byte-diff proof and the import-subset guard (Step 2 #6).
- Claim a `commit→green` saving for a change that is off the critical path today (Step 1).
- Re-litigate an idea already in the audit's "Dropped" list without a concrete argument for why this variant differs.
- Treat a single run, or local timing, as proof.

## Appendix — `docs/ci_optimization_audit.md` skeleton

Create this on the first acceleration pass. Its section headings are the fold targets `ci_audit_fragments.py --collect` looks for, so keep them — every later entry arrives as a fragment (Step 4), never as a direct edit:

```markdown
# CI Optimization Audit — <repo>

## Environment
- Runners: <topology — shared Mac? how many slots? which co-tenant repos?>
- Cores / RAM: <...>

## Baseline (<date>)
| Job | Median wall | Run IDs sampled |
|-----|-------------|-----------------|
|     |             |                 |

## Known bottlenecks
| # | Bottleneck | Status | Safe to touch? |
|---|-----------|--------|----------------|

## Tried & measured
| Date | Change (PR) | Old median | New median | Verdict |
|------|-------------|-----------|-----------|---------|

## Dropped during review (landmines — do not re-litigate)
| Idea | Why rejected (measured) | Date |
|------|------------------------|------|
```
