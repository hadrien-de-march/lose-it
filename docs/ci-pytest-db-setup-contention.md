# pytest DB-setup contention — diagnosis and remediation

A pattern measured on a consumer's database test lane, recorded here because it
recurs in any suite that gives each test its own PostgreSQL database cloned
from a template. Read it before tuning a DB lane's worker count — and with
[ci-optimization.md](ci-optimization.md) and your repository's CI optimization
audit (`docs/ci_optimization_audit.md` plus its pending fragments).

## Symptom

DB shards spend about HALF their wall time in setup, not in test work. The
per-test duration report shows:

- a large SETUP column (tens of seconds) on tests whose bodies are trivial;
- one huge CALL duration on the first test of a shard (87 s measured) — a
  first-test-in-shard penalty: setup cost of the worker that lost the race leaks
  into its first test's call time when async fixtures run inline.

## Root cause

```python
def _create_test_db(db_name: str) -> None:
    cur.execute(f'CREATE DATABASE "{db_name}" TEMPLATE "{TEMPLATE_DB}"')
```

PostgreSQL serializes `CREATE DATABASE … TEMPLATE` per cluster. With N xdist
workers each cloning once per test, every clone waits behind the others; at
50-200 ms per clone plus occasional cold-cache hits, that compounds into
seconds of setup per test. The per-test isolation fixture is correct and the
unit cost is already minimal — **the bottleneck is the NUMBER of clones**, not
their cost.

## What does not work

| Attempt | Why it fails |
| --- | --- |
| More xdist workers | Measured regression: 4 → 10-12 workers took a lane from 190 s to 275 s. More workers = more clone contention plus CPU starvation. Record the locked worker count in the audit. |
| Module-scoped engine + TRUNCATE without loop scoping | pytest-asyncio runs each test in its own event loop by default, so a module-scoped async engine used from a function-scoped session raises `Event loop is closed` / `Future attached to a different loop`. |
| A global `tmp_path_retention_count = 0` | Broke xdist's shared base tmp in the donor's attempt. |
| Skipping or xfailing slow tests | Coverage loss, and forbidden by the testing standards. |
| Any change without profile data | Guessing is how the worker-count regression shipped; measure on the production lane first. |

## Remediation tracks, in order

1. **Convert spurious DB tests to pure unit tests.** A test that asserts on
   Python object state (a `repr`, an in-memory computation) after a flush does
   not need a database; one measured conversion went from 42 s to ~0 ms. Keep
   tests whose assertion reads a DB invariant (a CHECK constraint, a
   round-trip).
2. **Module-scoped engine for clearly isolated files.** For a file whose tests
   touch only a known, disjoint set of tables and seed idempotently, share one
   cloned database per module and reset those tables per test:

   ```python
   @pytest_asyncio.fixture(scope="module", loop_scope="module")
   async def _module_engine():
       async with isolated_test_engine("module_name") as engine:
           yield engine

   @pytest_asyncio.fixture(loop_scope="module")
   async def db_session(_module_engine):
       async with AsyncSession(_module_engine) as session:
           await session.execute(text("DELETE FROM the_one_table"))
           await session.commit()
           yield session
   ```

   and mark each test `@pytest.mark.asyncio(loop_scope="module")`. Validate on
   ONE file inside the CI container first, then the whole lane (cross-file
   leakage), then compare one full CI cycle's wall time.
3. **Pool-and-recycle databases** (architectural; big win, big risk). Create N
   databases in parallel at session start; a test acquires one and the fixture
   truncates every table on release. It removes `CREATE DATABASE` from the
   per-test critical path, but every test must honour a TRUNCATE contract (no
   schema changes, no objects that survive TRUNCATE) — audit callers that
   create tables, such as migration tests, first. Dedicated PR, instrumented
   run.
4. **Make each clone cheaper** (exploratory). Shrink the template (heavy
   test-only seed data inflates every clone) and check whether
   `max_connections` is the real ceiling. Measure before changing anything.

## Recording the outcome

Every attempt — kept or dropped — goes into the CI optimization audit as a
fragment (`docs/ci_optimization_audit.d/<slug>.<section>.md`, see
[the fragment README](ci_optimization_audit.d/README.md)), with the lane's
wall time before and after on the same runner class.
