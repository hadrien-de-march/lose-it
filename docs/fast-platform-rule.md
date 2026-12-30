# Fast platform configuration rule

## The merge gate: `merge.gate` (hstack#6696)

Founders' decision, 2026-12-18, DECIDED on hstack#6696 for every repository: a green review plus no
conflict merges, and all the rest is fixed afterwards. The BASE `.hstack.yaml` key `merge.gate` takes
two values, read from the base like `fast_platform`, so a PR cannot change its own gate:

- **`review_and_no_conflict`** (the default when the key is omitted): a PR merges on a GREEN Agent
  Review verdict for its exact head (PASS, or MEDIUM-only with its validated deferral) plus no
  conflict. `quality`, `managed-drift-guard`, `merge_gate.never_waived_checks`,
  `merge_gate.focus_shed_checks`, the tests-green gate and the preflight's CI-agreement check are not
  merge gates: whatever is red after the merge is fixed afterwards. A HIGH, a `DESIGN_CONFLICT`, a
  verdict for another head, a MEDIUM-only verdict without its validated deferral, a conflict, a
  `do-not-merge` hold and a live writer lease of another handler still refuse. So does a head that
  brings a file or a function over its size limit (`scripts/size_merge_gate.py`, exit 17, founders'
  decision, 24 December 2026), whatever this key says, unless the change carries the line
  `Size deferred: <why now>` (founders' decision, 25 December 2026). The merge janitor's
  prefilter owes no lane and its rendered `REQUIRED_CHECKS_GATE_MERGE` is `False`.
- **`checks`**: the `fast_platform` gate below, unchanged.

Any other value refuses the merge (and `hstack sync`), naming the file and the two allowed values. A
base with no `.hstack.yaml` at all keeps `checks`, as it keeps the rule OFF. The shell protocol of
`fast_platform_rule.py --merge-knobs` gains a sixth line, the gate; under the review gate its second
and fourth lines (the mandatory and focus-shed lanes) are empty and its fifth reads `true`.
`merge.gate` decides the MERGE only: PR CI still runs `quality`, the drift guard and the lanes
`fast_platform` selects, and deploy proofs keep their exact-SHA `quality`.

## Fast platform rule

The top-level `.hstack.yaml` boolean `fast_platform` defaults to `true`: an
existing mapping without the key enables the rule. Explicit `false` disables
it; explicit `true` enables it. Strings, numbers and null are rejected.
While on, the separate PR test lanes are not run per PR (the tests run inside `quality`, see below); under `merge.gate: checks`, merges require Agent Review
and all `merge_gate.never_waived_checks` (including `quality`). The existing review,
label, stub, disposition and drift guards still apply. Deploy proofs use the
per-shard TTL rule and retain exact-SHA quality. The TTL is `deploy_evidence.proof_ttl_hours`, 192 h by default (7 days + 1 day grace; it was 72 h until 2026-11-14), and a shard's green job stays a proof until it expires, whatever test files were edited since.

Merge gates and PR CI read the BASE branch's config, so a PR cannot turn the
rule on for itself. Set it to `false` in a one-line PR to turn it off for the
next runs and merges. An open PR gets its lanes on its next push or run.
Already-merged PRs owe no tests; no deferred status, restoration or owner is
created by this rule.

## PR-time tests under the rule: `fast_platform_pr_tests` (#4475)

Tests run on every pull request, in every repository, as a report and not as a merge gate (founders'
decision, 2026-12-23, hstack#7354). The rule's PR `quality` job runs the FULL gate, as it does with the
rule off: through the host semaphore, the consumer hook `scripts/run-local-quality-gate.local.sh` when
one is installed, else the canonical ruff/mypy/pytest and frontend body. A repository that wants only a
quick subset at PR time puts that subset in its hook. The top-level boolean
`fast_platform_pr_tests: false` in the BASE `.hstack.yaml` keeps the STATIC gate only
(`run-local-quality-gate.sh --static`: lint, type-check, no test, the hook not called).

hstack itself sets `false`, since its suite takes hours: its own `quality` job runs the guards of the changed
records, then the test files the PR adds or edits, then for at most 30 s the tests that name the PR's changed code
(`record_coupled_tests.py --changed-tests --source-tests 30`). A failed one turns `quality` red and does what any
red `quality` does (below): it is a report under `merge.gate: review_and_no_conflict` and gates under `checks`. A
test the PR did not touch can be red because `main` already is, so compare with `main` before changing the PR.
What did not run is named in the job summary with its reason, and is not a failure. A test marked `full_history` reads
older commits than the job's checkout holds, so it is left to the shards.

- **Default `true`** since hstack#7354 (it was `false` from hstack#4475); strings, numbers and
  null are rejected by `hstack sync` and by the PR workflow. It reaches a consumer at its next
  `hstack sync`, because the default lives in the rendered workflow.
- **A report.** Under `merge.gate: review_and_no_conflict` a red `quality` refuses no merge. Under
  `merge.gate: checks` `quality` still gates, tests included.
- **A merge does not cancel it.** The merged-close canceller keeps a `CI` run whose `quality` job is
  unfinished, or has no row yet because a job it `needs` still waits for a runner. A run with an
  unfinished Agent Review is cancelled as before, and so is an abandoned PR. Where the
  canonical `quality` job reports this way it needs no `merge_gate.run_after_merge_checks` entry.
  Where the CI janitor (`host-janitor-tick.sh`) is scheduled, its first sweep still cancels the first
  attempt of a run whose PR is closed or whose branch is gone, `quality` included.
- **A red does not cancel the run.** The job's fail-fast step leaves the run's Agent Review and its
  declared `ci_execution` lanes alone, so a red test neither holds the merge nor goes unposted.
- **A red of a merged PR is posted.** When `quality` ends after the merge, the `quality (report)` job
  comments on the merged PR and files one issue. When it was red already, `guarded-gh-pr-merge.sh` does
  the same right after the merge (`red_lane_at_merge.py`), unless each failed step judges only the pull
  request or is repeated by main's own quality job, whose red Main Red Issue files. A report job that
  has yet to start files the red itself; one that runs is waited for.
- **To have the merge log name a red `quality`**, list it in `merge_gate.advisory_check_patterns`.
- **Read from the base**, by the same `focus-review-gate` step that reads
  `fast_platform`, so a PR's own `.hstack.yaml` edit applies from the next PR
  after it merges.
- **No new gate.** The tests run inside the `quality` job, so the merge gate and
  `select-lanes`/`CI gate` (still shed) are unchanged; the `quality` job's wall
  grows by the suite's time.
- **Only the canonical `quality` job.** A repository whose declared
  `ci_execution` graph owns its quality lane keeps that graph's behaviour.
- `check-platform` grades the `quality` job wall, tests included, in the
  `ci_pr_lane_wall` row against `check_platform.pr_lane_bound_seconds`.

## Timed windows retired

Timed focus-review and deploy-focus-quality windows are retired (#4114).
`fast_platform.py --on/--off/--resume/--stop/--time` and the former
`focus_review.py` start/stop/renew/resume commands refuse non-zero before any
mutation. Set `fast_platform: true` or `fast_platform: false` in the base
`.hstack.yaml` through a PR instead. Status commands report only the base rule.
Stale repository variables are ignored, including unexpired or malformed values.
No owner, variable, drain, renewal or restoration is needed.

## Deploy fast path: one SHA, already green, ship-only (#4341)

Under the rule only exact-SHA `quality` gates a deploy (or, for a repository
that releases by tag, a release), and a deploy must start shipping inside the
Phase 0 budget (`deploy_evidence.phase0_budget_seconds`, 600 s). Three rules
keep it there; the reference consumer ruled them, and they bind every
repository that uses the `deploy_evidence` group.

1. **Pick ONE SHA and never retarget it** mid-Phase-0. Aim at the newest
   first-parent commit of the deploy branch whose exact-SHA `quality` is
   already green: the branch tip usually has no verdict yet, so a deploy that
   targets it waits on a run. `python3 scripts/newest_green_quality_sha.py`
   names that commit and how many first-parent commits it is behind the tip.
   It walks at most `deploy_evidence.newest_green_scan_limit` commits (default
   20; `--limit` overrides), never walks a merge commit's second parent, judges
   quality by the gate's own `ensure_exact_quality_decide` rule, and starts
   nothing. Exit 0 found, 1 none within the limit (the message names it), 2
   unreadable (never read as "none"). A later merge ships with the next deploy.
2. **A ship-only step needs no CI evidence.** A step that only copies built
   artefacts to the target and starts nothing reads no evidence and prints the
   loud line `SHIP-ONLY: CI evidence NOT READ`; any step that starts something
   still requires evidence.
3. **A test-shard gap is never a reason to ask the operator for an evidence
   exception.** With exact-SHA `quality` green and only a shard proof owed,
   dispatch the shard producer (the gate does, without waiting) and re-run it.

A repository that also enables the `deploy` group finds the same three rules in
its deploy runbook, section "The fast path".

## Compatibility

An omitted key is `true`, in both source config and older rendered
`deploy_evidence_config.json`. This implements the DECIDED comment on #4228.
Consumers retain their pinned behavior until their next `hstack sync`; this
change edits no consumer config, repository variable or installed service.
Hstack's own explicit `fast_platform: true` stays unchanged.

The rule does not require a cadence workflow. Consumers without cadence run
their tests through Main CI after merge. PR CI still produces `quality`, Agent
Review and managed drift; no shard table or deploy JSON is needed to merge.
The `deploy_evidence` template group remains opt-in. With it disabled, no deploy
evidence gate or config is installed or invoked by PR merge admission. With it
enabled and `shard_lanes: []`, the gate records `no shard lane configured` and
checks exact-SHA quality and any configured by-hand statuses: it never queries,
dispatches or waits for a shard/cadence producer. A manually invoked gate with
missing deploy JSON still refuses with the named `hstack sync` remedy; it never
invents deploy proof. Quality waits retain the bounded Phase 0 deadline.

A missing file is distinct from a missing key. In particular,
`focus_shed_green_check.base_rule` keeps API HTTP 404 (no `.hstack.yaml`) OFF,
but an existing mapping without the key is ON. The runtime CI reader and
status API keep the same 404 behavior. Authentication/server/read failures
still refuse; they never enable the rule.


## Reader audit (#4228; extends #4099)

The canonical readers below cover lane selection, merge admission and deploy
proof. Packaged templates and synced scripts carry the same implementation.

| Reader / caller | Rule behavior |
| --- | --- |
| `ci/workflows/ci.yml.j2`: `focus-review-gate` | Reads the PR base SHA's config via the GitHub contents API without reading any window; validates `fast_platform` and `fast_platform_pr_tests` as booleans, both before it writes any output, so a refused key publishes nothing (#4496). No head checkout supplies policy. |
| Same workflow: `select-lanes`, `ci` | Skip under the rule. No pending deferred status is posted, and no restoration is needed. Native test jobs become terminal skipped through their selector dependency. |
| Same workflow: quality and declared execution invocations | Run the full quality gate (the static one when the base sets `fast_platform_pr_tests: false`) or the declared quality owner; the inline quality job fails closed when `focus-review-gate` failed or left `fast_platform_pr_tests` unset under the rule (#4496); pass a complete all-false test-lane receipt to the execution graph. Test jobs skip; non-test gates and exact-SHA aggregates remain. |
| Hstack's own `.github/workflows/ci.yml` | Uses the same base reader and skip conditions, including its custom targeted selector. Its standalone `quality`, Agent Review and drift jobs continue. |
| `guarded-gh-pr-merge.sh`, `merge_gate_knobs.py`, `fast_platform_rule.py` | Read `origin/<base>:.hstack.yaml`. Retain review, drift and every never-waived lane; require successful never-waived rows. All final review, disposition-digest (exit 11), stub, hold-label, conflict and merge-boundary checks remain. |
| `pr-merge-preflight.sh` | Refreshes the actual base, reads the same blob and filters waived lanes; independently proves exact-head never-waived checks. |
| `focus-aware-merge-flow.sh` | Reads the actual base rule and calls guarded merge directly in both states, without nonce, expiry, ledger or deferred-CI dispatch. |
| `focus_shed_green_check.py` | Reads the base rule; its window-specific obligation is inapplicable when on. `never_waived_green_check.py` remains independent and mandatory. |
| `_own_pr_review_state_ci_probe.py`, via `own_pr_review_state.py` | Both own-PR daemons classify only the retained base-owned rows under the rule. Red or pending test lanes do not cause unnecessary reruns. Final merge still uses the guarded entry point. |
| `merge_sweep_facts.py`, `merge_sweep_wrapper.py` | Janitor facts already require the configured never-waived lanes; its merge wrapper uses focus-aware/guarded merge. It has no independent window waiver to update. |
| `pr-finish-deferred-merge*` and sync/daemon merge callers | Delegate admission to preflight and the final guarded merge. No separate rule source. |
| Timed-waiver proof helpers (stale-map check, full-main contract and preflight, landing state) | Deleted in #4116: only the timed-window route invoked them. Drift and never-waived safety remain. |
| `deploy_focus_quality.py:read_waiver_window` | Rendered `deploy_evidence_config.json.fast_platform` yields an active policy reading without fabricating a window or reading variables. Missing field is true; malformed values refuse. The window parser and store were deleted in #4116. |
| `deploy_evidence_gate.py` | Uses that policy reading. Its existing per-shard TTL calculation already applies independently of the window, and only the TTL expires a green shard (test-file edits do not); exact-SHA quality, partition completeness, expired/missing-shard refusal and by-hand checks remain mandatory. |
| `check_platform/deploy.py`, `check_platform/ci.py` | `deploy.py` reports PASS “fast platform rule ON (.hstack.yaml)” without asking window readers. `ci.py` grades the job wall of the merge-gating PR jobs (`quality`, `managed-drift-guard`) under the rule (#4475) and is NA with the rule off. Other quality/proof measurements remain measured. |
| `check_platform/windows.py`, `pr_lane_wall_report.py` | The board reads only the rule. Historical lane-wall reports classify recorded workflow shape and never authorize a gate. |
| `fast_platform.py`, direct deploy-window status/control | Only status is supported; all window mutations refuse with the base-config PR remedy. The composer backends were deleted in #4116. |
| `focus_review.py` | Reports the rule through `status` and refuses every other command. The controller parts (`focus_review_part01`–`20`) were deleted in #4116. |

The CI decision is runtime base-SHA policy, not sync-time interpolation. A PR
against an explicitly false base still receives that base's false decision. The
merge tools likewise read the fetched base blob, never the working-tree file.
A malformed value refuses policy resolution. The false path runs ordinary
gates and ignores every stale window variable; no consumer pins are changed.

### Inputs and failure behavior

All boolean readers below use absent → ON, false → OFF, true → ON and reject
non-booleans. Typed constructors are not parsers; their callers validate first.

| Reader | Missing/unreadable input (preserved) | No shards/cadence/deploy JSON |
| --- | --- | --- |
| `config_root.HstackConfig`, `fast_platform_policy.parse_fast_platform`, `config_assemble` | Constructor defaults true; file loading raises `HstackConfigError` for a missing/unreadable file or invalid mapping. | No deploy group is enabled by this default. |
| `deploy_evidence_policy.evidence_config`, `evidence_config_json` | `fast_platform` is now a required keyword from validated config; no implicit fallback. | Empty shard list renders normally; group remains opt-in. |
| `fast_platform_rule.enabled`, `base_text`, `base_enabled` | Git missing file returns empty text/OFF; blank text stays OFF. Git failures raise, CLI exits 2 with diagnostics. Without PyYAML, any non-blank config is refused (exit 2); the rule is never guessed from a text search, because an omitted key means ON and YAML can spell the key in forms a search misses. | Mandatory set is quality + drift + configured never-waived checks, independent of deploy evidence. |
| `fast_platform_rule.status`, `focus_review.py`, `fast_platform.py`, deploy status | API 404 stays OFF; other API/git/parse errors exit 2. No working-tree policy. | No deploy JSON or cadence read. |
| `merge_gate_knobs --include-rule`, guarded merge, preflight, focus-aware wrapper | Delegate to the same base reader; unreadable policy refuses. | No evidence/cadence prerequisite; review and mandatory exact-head lanes still gate. |
| `focus_shed_green_check.base_rule`, `run_gate` | HTTP 404 stays OFF, other read/parse failures refuse. `run_gate` requires an explicit policy argument. | ON returns named “lanes not owed” without querying shed checks. |
| `ci.yml.j2` inline evaluator and hstack's `ci.yml` | HTTP 404 explicitly supplies false; other API failures, invalid YAML/non-mappings and file errors fail the job. | Selector/test lanes skip; static quality and drift remain. No cadence prerequisite or deferred status. |
| `deploy_evidence_config.rule_bool`, `load`, `EvidenceConfig` | Missing field defaults true; missing/unreadable JSON, malformed JSON/schema/contract still raise `EvidenceConfigError`. | Empty shards supported. Missing whole JSON never becomes a successful proof. |
| `deploy_focus_quality.read_window`, `read_waiver_window`, `WindowReading` | Reads validated `EvidenceConfig`; `WindowReading` requires explicit rule state, including unreadable readings. | No API window/cadence lookup. |
| `deploy_evidence_gate` | Config errors refuse; unreadable quality/shard/window proof remains UNKNOWN. | Empty shards produce named SATISFIED shard component; exact-SHA quality remains mandatory, bounded waits unchanged. |
| `check_platform.windows`, `ci`, `deploy` | Config load errors remain CLI errors; credential refusal remains UNKNOWN. | ON reports PASS rule / NA PR lane wall; no missing-cadence merge requirement. |
| Dashboard `kpi.windows.rule_kpis` | Delegates to `fast_platform_rule.enabled`; base read failure remains caller error. | Rule rows require no deploy JSON; deploy-proof KPI remains separately unmeasured if absent. |
| Own-PR CI probe | Same base reader; read/parse errors are UNKNOWN with diagnostic, never waived. | Only retained rows gate its classification. |
| Merge-sweep facts/wrapper | No independent rule reader: configured never-waived facts and own-PR classifier; final guarded merge revalidates the base. | No shard/cadence fact; an empty configured set is named, never authority to bypass final quality/drift gates. |
