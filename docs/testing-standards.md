# Testing Standards

Canonical, fleet-wide. Synced to every hstack-adopting consumer. These rules govern what ships with a change, how tests are structured, and how CI proves the suite still exercises real behavior. Terse by design — each rule is a contract, not a suggestion.

## Coverage obligations

- **New modules ship with tests in the same PR.** A module without tests is an incomplete module — "will add later" is a regression that never lands. Backend: pytest in the same diff. Frontend (where React is used): a `.test.tsx` in the same diff. WHY: untested code is unverified code, and a follow-up PR to add tests is a promise the backlog will break.

- **Hstack-managed paths are test-exempt for the consumer.** Canonical files synced from hstack ship their tests upstream; a consumer does not re-test them, and the "new module ships with tests" rule MUST NOT gate an hstack-sync PR. WHY: a sync PR re-renders managed files byte-for-byte — demanding consumer tests on canonical code both duplicates upstream coverage and blocks the very sync it should wave through. Scope the coverage obligation to non-managed paths.

- **Every public surface in a new module gets ≥ 1 test.** Every exported function, class, and endpoint needs at least one test exercising it. Only a genuinely throwaway one-off script is exempt — a shipped library, endpoint, or infrastructure module is not "a script" no matter how short. WHY: "it's just a small module" is how untested endpoints reach production; the exemption is for code that runs once and is deleted, not for code that others import.

## Structure

- **Co-locate tests with the code under test.** Put the pytest module beside the code it covers; put the `.test.tsx` beside the component (where React is used). WHY: a test that lives next to its subject is found, run, and updated together with it — a distant `tests/` mirror rots out of sync.

- **No skipped tests.** No `@pytest.mark.skip`, no `@pytest.mark.xfail`, and no `.skip` in the frontend runner (e.g. vitest, where used). If a dependency, clock, or service is in the way, mock it and exercise the real code path. WHY: a skipped test is a green check that verifies nothing — it hides the exact regression the test was written to catch.

- **Tests run on the CI runners first.** Where the repo has `.github/workflows/agent-pytest.yml`, an agent runs `scripts/gated-pytest.sh --remote <test files>`: it tests the exact commit on a CI runner and exits with pytest's own status (75 means no result was proven, never a pass). Commit first, name only the files the change needs, and rerun only what failed; a file already green at that commit is not run again before the push. A local run is the fallback when that route cannot answer: a few named files, through the gate below, with the reason in the PR body. WHY: the development host is shared, and a whole suite there slows every other session and still proves another machine than the one that gates.

- **Run local pytest through the repo's gate where it ships one.** Where the repo has `scripts/gated-pytest.sh`, run every local pytest through it as a drop-in prefix (`scripts/gated-pytest.sh -n 4 tests/test_foo.py`), never bare `pytest`. WHY: CI runners share the host with every agent session; the host admission gate can only bound load if every heavy test run takes tokens from it, and measured on one shared host, 16 of 33 live pytest processes came from agent worktrees outside the gate (load 322 on 16 cores), so CI lanes burned their whole load budget waiting on load they could not influence. A lone run costs nothing (a quiet host admits in 0 s), local runs yield to PR CI, and the script is a no-op inside CI and off macOS. Where the repo ships the exact-commit test workflow, a run with no route flag on a macOS development host goes to a CI runner by itself (`agent_pytest.default_route`); `--local` keeps one run on the host. Bypass deliberately with `UNIT_GATE_DISABLE=1`; never by calling `pytest` directly out of habit.
- **Prove a guard test red with `scripts/swap-proof.sh`, never by hand.** Where the repo has the script, commit the fix and its test, then run `scripts/swap-proof.sh --file <source> --test '<test arguments>' -- <command that puts the bug back>`. It answers PROVEN only when the test is green on HEAD and fails with the bug back. WHY: a guard that stays green without its fix guards nothing, and the hand-made cycle loses work: an undo from HEAD deletes an uncommitted fix, an interrupt leaves the bug in the source, and a pattern that matched nothing reads as a pass. The script breaks a throwaway copy, never your checkout, and runs the test on a CI runner unless `swap_proof.test_command` in `.hstack.yaml` says otherwise.

## Isolation

- **One isolated, throwaway DB engine per test; `tmp_path` for artifacts.** Database integration tests run against a per-test isolated engine (or the consumer's equivalent test-engine helper); file-producing tests write under `tmp_path`. WHY: shared state between tests turns ordering into a source of flakes and lets one test's residue silently pass or fail another.

- **Never run destructive schema ops against the shared dev database.** No `drop_all` / `DROP` / `TRUNCATE` against the shared dev or CI database — destructive schema operations belong only inside an isolated, disposable engine. WHY: one `drop_all()` pointed at the wrong URL wipes the dev database for everyone, and the blast radius is not worth the convenience.

## CI guards

- **API coverage is a principle, not a specific script.** A meta-test walks the router/endpoint table and fails CI on any route with zero tests. State and enforce it as a principle so a consumer's existing checker (name, path, mechanism) satisfies it — do not mandate one implementation that would collide with what a consumer already ships. WHY: routes are the highest-value untested surface; a mechanical walk of the route table is the only way to guarantee none slip through as coverage is added ad hoc.

- **Registry-driven guards iterate every registered component.** For any plugin/component registry (where one is used), a CI guard iterates every registered entry and exits non-zero if any entry fails against committed synthetic seed data. WHY: a registry is an open set — a per-component test each author remembers to write leaves gaps, but a guard that enumerates the registry itself cannot forget a new entry.

- **Run the real pipeline in a guard — never mock or skip the component under test.** A registry/component guard must execute the actual pipeline and validate its real output. Do not mock the component the guard exists to check, and do not fabricate the "expected" rows — that defeats the guard. WHY: a guard that stubs its own subject or asserts against hand-written expectations proves only that the stub matches the fabrication, never that the component works.

- **Fix the data or the component — never lower the bar to pass CI.** When a registered component cannot meet a CI quality bar on the seed data, repair the seed data or the component. Loosening the threshold, widening a tolerance, or adding a skip to get green is forbidden. WHY: a threshold lowered to pass CI silently retires the exact check that was catching a real defect — the failure is the signal, not the obstacle.
