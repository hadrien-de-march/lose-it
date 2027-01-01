---
name: bulk-shorten
description: "Parallel code size reduction & pattern abstraction. Spawn N agents to break down oversized files, functions, and classes and extract repeated logic into shared modules. Repo-agnostic — detects this repo's source layout, quality gate, and agent-ownership map at runtime. Use when the user says 'bulk shorten', 'shorten', 'reduce file sizes', or 'break down big files'."
aliases: ["bulk shorten", "shorten"]
---

# Bulk Shorten — Parallel Code Size Reduction & Pattern Abstraction

You are the orchestrating agent running a bulk code shortening sweep. Spawn `$ARGUMENTS` parallel agents (default: 4 if no number given) to find and break down oversized files, classes, and functions across this repository.

This sweep has **two lanes**:
1. **Size reduction** — break down oversized units (files, functions, classes, components)
2. **Pattern abstraction** — find repeated logic patterns across files and extract them into shared modules, services, or utilities

This command is **repo-agnostic**: it ships to every hstack-managed repo, so it never assumes one repo's directory layout, language mix, gate commands, or agent roster. **Detect them at runtime in Step 0** — everything downstream keys off what you find there.

## Step 0 — Detect this repo's shape (do this yourself, before spawning anything)

1. **Repo root** — `git rev-parse --show-toplevel`. Every path below is relative to it; pass the absolute root to each sub-agent.
2. **Stack & gate** — read this repo's `CLAUDE.md` / `AGENTS.md` "Build & Test Commands" and "Stack" sections. They are the source of truth for the lint and type-check commands, and for where tests run. Agents run the static gates; the tests run in the pull request's CI. `scripts/run-local-quality-gate.sh`, where it exists, is the full gate with the tests: it is for a CI machine, never for a shared development host.
3. **Source directories** — detect, never hardcode:
   - **Python** — the package tree(s) in the repo, found from `pyproject.toml` / `setup.cfg` plus the presence of `__init__.py` (commonly a `src/<pkg>/` tree or a `<service>/app/` tree).
   - **Frontend** — a directory carrying `tsconfig.json` / `package.json` with `.ts`/`.tsx` sources (commonly a `frontend/src/` tree).
   - A repo may have **only Python**, only a frontend, or both. Skip the lanes and gates for any language that is absent.
4. **Ownership map** — if an `AGENTS.md` defines named agents that own path globs, batch work by owning agent (Step 2). If there is **no** ownership map (e.g. a solo or meta repo), batch by top-level module/directory instead.
5. **Coordination protocol** — note whether the repo has a `coordination/` directory of numbered request files. Step 4 files a notice there only if it exists.

## Thresholds

| Unit | Soft limit | Hard limit | Action |
|------|-----------|------------|--------|
| **File** | 400 lines | 600 lines | Extract helpers, split into submodules |
| **Function/method** | 30 lines | 60 lines | Extract sub-steps into private helpers |
| **Class** | 200 lines | 350 lines | Extract mixins, split responsibilities |
| **Frontend component** | 200 lines | 400 lines | Extract sub-components, custom hooks |
| **Route handler** | 30 lines | 50 lines | Move logic to the service/library layer |

**Function/method limits count executable lines** — blank lines, comments, and docstrings are excluded, matching `docs/engineering-standards.md` "Code size limits". The other rows are total physical lines. Limits are exclusive bounds: a unit AT the limit (exactly 30 executable / 400 total lines) already violates it, so scan and confirm with at-or-above comparisons.

## How To Execute

### Step 1 — Scan

Run this scan yourself (do NOT use a sub-agent for it). The commands below show the **shape** — substitute the real source directories you detected in Step 0:

```bash
# The block runs in a subshell, so its options never change your shell. pipefail
# fails a scan when any stage fails (with `-exec wc -l {} +`, find exits non-zero
# when wc cannot read a file); errexit stops the block, with that status, at the
# first scan that fails, so a later scan cannot hide it.
(
  set -o errexit -o pipefail

  # Each root is bound once (quote one that holds a space). A relative root gets
  # a `./` prefix, so every path find hands to wc starts with `./` or `/` and is
  # never read as an option (a root named `-x`). Each root must then be a
  # directory, or the block stops naming it: find would report a dangling
  # symlink, or a root that is a file, as an empty tree. `[ -d ]` is true for a
  # symlink to a directory, and `find -H` follows that root and no symlink below
  # it.
  py_dir=<python-src-dir>
  case $py_dir in /*) ;; ?*) py_dir=./$py_dir ;; esac
  [ -d "$py_dir" ] || { printf 'bulk-shorten: scan root is not a directory: %s\n' "$py_dir" >&2; exit 1; }

  # Files over the soft limit, per detected Python source dir. `-type f` keeps a
  # directory such as `generated.py/` away from wc while find still descends
  # into it. The summary line of a wc batch is exactly two fields,
  # `<count> total` (LC_ALL=C keeps the word untranslated); a file row always
  # has its path after the count.
  find -H "$py_dir" -type f -name "*.py" -exec env LC_ALL=C wc -l {} + | awk '!(NF == 2 && $(2) == "total") && $(1) >= 400' | sort -rn

  # Files over the soft limit, per detected frontend dir (skip these four lines
  # if there is no frontend):
  fe_dir=<frontend-src-dir>
  case $fe_dir in /*) ;; ?*) fe_dir=./$fe_dir ;; esac
  [ -d "$fe_dir" ] || { printf 'bulk-shorten: scan root is not a directory: %s\n' "$fe_dir" >&2; exit 1; }
  find -H "$fe_dir" -type f \( -name "*.tsx" -o -name "*.ts" \) -exec env LC_ALL=C wc -l {} + | awk '!(NF == 2 && $(2) == "total") && $(1) >= 400' | sort -rn
)
```

Also find long functions by scanning for definition keywords and counting the lines between consecutive definitions. That def-to-def span is only a CANDIDATE filter: it counts physical lines, while the function threshold counts executable lines — confirm a candidate actually has 30 or more executable lines (excluding blank lines, comments, and docstrings) before listing it as a violation.

#### Pattern Abstraction Scan

After the size scan, run a **pattern-repetition scan** to find duplicated logic that should be extracted into shared modules:

1. **Repeated data-fetching patterns** — identical or near-identical DB query shapes (same query, same date-range filter, same loop-and-aggregate) appearing in 3+ files. These should become a service method or repository helper in the repo's backend/library layer.
2. **Repeated computation patterns** — the same numerical recipe copy-pasted across modules (rolling-window stats, returns, z-score normalization, ratio calculations). These should become functions in the repo's shared `utils`/helpers layer.
3. **Frontend logic that belongs in the backend** *(only if the repo has a frontend)* — non-trivial business logic living in `.ts`/`.tsx` files: data transformations, metric computation, filtering/sorting that mirrors backend logic, inline formulas. Push it to a backend endpoint or shared utility so the frontend only renders.
4. **Repeated API/response shaping** — multiple handlers manually building the same response structure (same dict shape, same pagination, same error-wrapping). Extract into response helpers or shared schemas.
5. **Copy-pasted config/threshold constants** — the same magic number defined independently in multiple files. Consolidate into a single constants module.

Generic scan helpers (substitute the detected dirs):
```bash
# Same subshell, pipefail and errexit as the size scan, and the same root binding,
# root check and file selection (`find -H "$py_dir" -type f`). awk matches the lines instead
# of `grep -r`: a tree with no match is an empty result, not grep's status 1, and
# BSD grep skips a missing directory without an error under `--include`. find
# fails on a missing directory and, through `-exec ... {} +`, on a file awk
# cannot read. The `./` prefix matters most here: awk reads an operand such as
# `src=v1/module.py` as a variable assignment, not a file, and then reads stdin;
# a path that starts with `./` or `/` is always a file to awk.
(
  set -o errexit -o pipefail

  py_dir=<python-src-dir>
  case $py_dir in /*) ;; ?*) py_dir=./$py_dir ;; esac
  [ -d "$py_dir" ] || { printf 'bulk-shorten: scan root is not a directory: %s\n' "$py_dir" >&2; exit 1; }

  # Repeated import clusters as a proxy for duplicated patterns (Python). The
  # last awk reads to the end where `head` would stop early, so pipefail never
  # turns a long listing into a SIGPIPE failure:
  find -H "$py_dir" -type f -name "*.py" -exec awk '/^(from|import) /' {} + | sort | uniq -c | sort -rn | awk 'NR <= 30'

  # Duplicated function names across modules (Python):
  find -H "$py_dir" -type f -name "*.py" -exec awk '/^(async )?def /' {} + | awk -F'def ' '{print $(2)}' | awk -F'(' '{print $(1)}' | sort | uniq -c | sort -rn | awk '$(1) > 1'
)
```

Collect findings into a **pattern abstraction list** with:
- The repeated pattern (what it does)
- Where it appears (list of files + line ranges)
- Proposed abstraction (target module, function/class name, signature sketch)

### Step 2 — Assign Work

Divide the violations into N batches (one per agent). Each batch should:
- **If the repo has an `AGENTS.md` ownership map**: group files by **owning agent** and never put two files from the same owned module in different agent batches (avoid merge conflicts). **If there is no ownership map**: group by **top-level module/directory** so each agent owns a disjoint slice of the tree.
- Balance work roughly equally across agents.
- **Include pattern-abstraction tasks** alongside size reduction. If a repeated pattern spans files in one batch, assign the extraction to that agent. If it spans multiple batches, assign it to whoever owns the target module where the shared abstraction will live.

### Step 3 — Spawn N Agents

Before launching, decide a concrete branch name for *each* sub-agent (e.g. `shorten/<timestamp>-${i}` or `shorten/<module-slug>`). Record them in the array the Step 4 backstop uses, and embed the concrete name into every sub-agent prompt (the orchestrator must know the names; sub-agents do not pick "their own"):

```bash
spawned_branches=()
for i in "${!batches[@]}"; do
  branch="shorten/$(date +%s | tail -c 8)-${i}"
  spawned_branches+=("$branch")
  # build the sub-agent prompt below, replacing the generic "your own branch"
  # sentence with the concrete: "Work on branch $branch off the latest origin/main..."
  # then launch (background / parallel runner / worktree-per-agent)
done
```

Launch all N agents in parallel (using the recorded branches). The brief opens with the header lines of the `critical` block of `docs/brief-template.md` (or of the repository's own brief template, where the Reference list of `CLAUDE.md` names one), each alone on its line, every `<...>` filled. Set the model and the effort of the launch, then append the batch and the instructions below.

```
Task class: critical
Owns PR: new: <the batch of files this agent shortens>
Changes: code
Handoff: 150 tool calls, PROGRESS.md in <the agent's private scratch folder>
Failure modes: <each way a split can change behaviour -> the test that holds it>
Premises: <each fact taken from another session, and the data read this turn that confirms it; or: none from another session>
Waits: foreground chunks of at most 150 s on <the whole exit condition>; never end the turn while it runs

You are a code-shortening agent. Claim your own worktree first, as this repository's
`CLAUDE.md` says, and work only there. Never edit, branch or commit in the shared
checkout or in <repo root from Step 0>, the folder this brief was written in.

Your batch of oversized files:
1. <path> (<N> lines, owner: <agent-or-module>)
   - function `<name>` is <N> lines → extract helpers
   - class `<name>` is <N> lines → split responsibilities
2. <path> (<N> lines, owner: <agent-or-module>)
   - extract sub-components / custom hooks (frontend)

Rules:
- ONLY break down code — do not add features, change behavior, or rename public APIs.
- Preserve all existing tests — if a test imports `from module import X`, X must still be importable from the same path. Re-export moved symbols from the original module if needed.
- After each file, run the lint and type-check commands from Step 0 on what you changed.
- After all files, run them on the whole tree, ONLY for the languages present in this repo. Run no test suite on a shared development host.
- Do NOT touch files outside your assigned batch.
- If a file has no test coverage, add a basic smoke test before refactoring.
- In your worktree, work on branch <BRANCH_NAME> (the exact name the orchestrator assigned you in its spawn loop above) off the latest origin/main; commit each file independently with the message "Shorten <file>: extract <what>".

Pattern abstraction tasks:
- When extracting a repeated pattern into a shared module, replace ALL call sites (not just one) with calls to the new shared function.
- New shared code goes in the layer this repo already uses (detected in Step 0): a pure-helpers / `utils` module for pure functions; a service/domain module for domain logic.
- Frontend logic pushed to the backend gets a corresponding API endpoint if the frontend needs the result.
- Add tests for every new shared function — the tests should cover the contract that all call sites depend on.
- Commit pattern extractions with the message "Abstract <pattern>: extract <what> from <N> call sites into <target>".

Delivery, once, after the last commit: push the branch and open one pull request with everything in it; the pull request's CI runs the tests. A test that fails there is repaired in the same pull request.
```

### Step 4 — Verify

After all agents complete:

1. **Verify every sub-agent actually opened a PR** (silent-completion backstop — hstack#376). A sub-agent can return a `completed` status — including a convincing summary of file counts and line deltas — and yet never push or open a PR (context-window exhaustion, prompt drift, etc.). Re-check structurally before declaring done:
   ```bash
   # NOTE: Step 3 (Spawn) populates spawned_branches[] with the exact concrete
   # branch names it assigned to each sub-agent (orchestrator-controlled, not
   # "their own"). This makes the hstack#376 delivery backstop actually execute.
   #
   # Verification is deliberately loud: gh/git probes do not swallow stderr
   # (no 2>/dev/null || echo 0, no unconditional redirs before || ALERT). On
   # command failure the real cause is surfaced so the orchestrator can
   # distinguish "sub-agent silent non-delivery (hstack#376)" from "the
   # verification command itself is broken (auth/network/rate/no-gh?)".
   for branch in "${spawned_branches[@]}"; do
     # Branch exists locally as a worktree?
     git worktree list | grep -q "$branch" || { echo "WARNING: branch $branch not found in worktrees"; continue; }
     # Branch pushed to origin? (loud: surface the actual ls-remote failure cause)
     if ! git ls-remote --exit-code origin "$branch" >/dev/null 2>&1; then
       echo "ALERT: branch $branch has local commits but is NOT pushed; the sub-agent stopped before delivery (hstack#376)"
       git ls-remote origin "$branch" 2>&1 | sed 's/^/  | /' || true
     fi
     # PR exists? (loud on gh failure; only a successful zero-length result means
     # the true "pushed but no PR" case for the hstack#376 backstop)
     if ! pr_json=$(gh pr list --head "$branch" --state open --json number 2>&1); then
       echo "ALERT: gh pr list verification itself failed for branch $branch (auth/network/rate-limit/no-gh-in-shell?)"
       echo "$pr_json" | sed 's/^/  | /'
     else
       # correct jq: length, not .[0].number which is "null" string on empty
       count=$(echo "$pr_json" | jq 'length' 2>/dev/null || echo 0)
       [ "$count" -gt 0 ] || echo "ALERT: branch $branch is pushed but no PR is open (hstack#376 silent-completion backstop)"
     fi
   done
   ```
   Treat any missing branch / unpushed branch / missing PR as a sub-agent delivery failure that the orchestrator MUST close out (push + open the PR from the worktree, using the spec the sub-agent received). Do NOT trust the sub-agent's `completed` summary alone — the silent-completion failure mode is real (hstack#376).
2. Read each pull request's CI: the tests of every module that was split must have run and passed. Where the pull request's CI does not run them, start them on a CI machine with the command `CLAUDE.md` names.
3. If this repo has a `coordination/` protocol, file a notice (e.g. `coordination/<NNN>_<your-agent>_to_all_bulk_shorten.md`) telling the agents who own the changed paths what moved.

### Refactoring Playbook

Use these patterns for each type of violation:

**Long file → split into submodules:**
```
# Before: <pkg>/big_module/router.py (900 lines)
# After:
#   <pkg>/big_module/router.py   (200 lines — thin HTTP handlers)
#   <pkg>/big_module/service.py  (300 lines — business logic)
#   <pkg>/big_module/helpers.py  (200 lines — utility functions)
```

**Long function → extract helpers:**
```python
# Before: def process_data(self, ...):  # 120 lines
# After:
def process_data(self, ...):  # 20 lines
    raw = self._fetch_raw_data(...)
    cleaned = self._clean_and_validate(raw)
    return self._compute_results(cleaned)
```

**Long frontend component → extract sub-components:**
```
// Before: function BigPage() { ... 600 lines ... }
// After:
//   BigPage.tsx              (100 lines — layout + tab switching)
//   components/DataTab.tsx   (150 lines)
//   components/ChartTab.tsx  (150 lines)
//   hooks/useBigPageState.ts (100 lines)
```

**Long route handler → service extraction:**
```python
# Before: 50 lines of DB queries inline in the route handler
# After:  the handler calls service.do_thing(db, params); the service holds the logic
```

### Pattern Abstraction Playbook

Use these patterns for repeated-logic extraction:

**Repeated computation → shared utility:**
```python
# Before: the same calculation inlined in 4 files
#   value = mean / std * sqrt(periods)  # in several modules

# After: a single helper in the repo's utils/metrics module
def annualized_ratio(series, periods: int = 252) -> float:
    ...
# All 4 call sites import it from the shared module.
```

**Frontend business logic → backend endpoint:**
```
// Before: a component computes weighted aggregates, z-scores, correlations inline
// After:  the frontend calls a backend endpoint that does the math; the frontend only renders the response
```

**Repeated query pattern → repository/service method:**
```python
# Before: 5 handlers each do:
#   result = await db.execute(select(Model).where(Model.date >= start, Model.date <= end).order_by(...))

# After: one helper in the repo's repository/service layer
async def get_by_date_range(db, start, end) -> list[Model]:
    ...
# All 5 handlers call get_by_date_range(db, start, end).
```

**Copy-pasted constants → single source of truth:**
```python
# Before: RISK_FREE_RATE = 0.05 defined in 3 different files
# After:  define it once in a constants module; all files import it from there.
```

### Do NOT Shorten

- **Test files** — long test files are fine (more tests = better).
- **Type / interface / schema declaration files** (`types.*`, `schemas.*`, `models.*`) — fine if they are just declarations.
- **Configuration / constant files.**
- **Generated or data files.**
- **One-off scripts / research utilities** (e.g. a standalone `scripts/` tools directory).

### Quality Checklist (per agent)

Before finishing, each agent must confirm:
- [ ] All refactored files are under the soft limit (or documented why they can't be)
- [ ] No public API changed (the same imports still work)
- [ ] The type-checker passes on the changed files (for each language present)
- [ ] The linter passes on the changed files
- [ ] All existing tests still pass in the pull request's CI
- [ ] Any new Python package directories have `__init__.py`
- [ ] All identified repeated patterns in this batch have been extracted into shared modules
- [ ] No business logic remains in the frontend that should live in the backend (if the repo has a frontend)
- [ ] New shared utilities have tests covering the contract all call sites depend on
- [ ] Duplicated constants are consolidated into a single source of truth
