# Bulk Architecture — Parallel Architecture & Test Quality Sweep

You are the orchestrating agent of an architecture clean-up. Spawn `$ARGUMENTS` parallel agents (default: 4 if no number given) to keep module boundaries clean, close gaps in the tests, remove dead code and repair what has drifted.

## Step 0: read this repository first (do this yourself, before spawning anything)

1. **Repo root**: `git rev-parse --show-toplevel`. Pass the absolute root to each agent.
2. **Commands**: the lint and type-check commands, and where tests run, as its `CLAUDE.md` / `AGENTS.md` say. Agents run the static gates; the tests run in the pull request's CI.
3. **Folders**: the folder of the application code whose sub-folders are its modules (for example `src/<package>`), the folder of its tests, and the folders nobody cleans (research, recorded data, generated files).
4. **Modules**: what each module is for, which part of it the others may use (its API, its service functions), and which modules everybody may import (models, settings, types). Where the repository has an ownership map, the owner of each.
5. **Parts that must fail alone**: does this code run the same work for several customers, accounts, tenants, regions or instances? Name them. None: leave out check 9.
6. **Rules of its own**: `docs/engineering-standards.md` and what `CLAUDE.md` says about design. They win over this checklist where they differ.

## What Each Agent Checks

### 1. Modules Talk Through Their API

- A file that imports the inside of another module instead of its API or its service functions
- Two modules that import each other
- Shared infrastructure (Step 0) may be imported by everyone

**Fix pattern:** Call the other module's service function. Where it has none for this, add one there.

### 2. Every API Is Tested

- An endpoint, a command or a public service function without a test
- A test that proves nothing (`assert status_code > 0`, a mock that returns what the test then asserts)
- A schema that no test fills

**Fix pattern:** One test for the good path and one for an error path of each.

### 3. What The Tests Leave Out

- A module that no test names
- An error path nobody tests: an `except` or a `catch`, a refused request, an empty list, the edge of a range
- A skipped test (`skip`, `skipif`, `xfail`, `it.skip`) that hides a real gap

**Fix pattern:** Add the missing test. Make a skipped test run with a fixture or a fake instead of accepting the skip.

### 4. No Dead Code

- A function, a class, a constant or a file that nothing uses
- Commented-out code of more than three lines
- A branch behind a switch that has had one value for so long that the other branch no longer runs

**Fix pattern:** Delete it. Do not comment it out, and leave no note that it was there: git keeps it.

### 5. No Data In The Code

- A table, a list or a mapping in the source that changes without the code: it belongs into a data file, the database or the settings
- A number that decides something and has no name and no source
- A path of one machine, and a local file read at run time by production code

**Fix pattern:** Move it to where the repository keeps such data. Where there is no such place yet, put it into one data file, and open an issue that names it: seen is better than hidden.

### 6. One Place Decides What Is Fresh

- The rule for when a cached or a computed value is out of date, written in more than one place
- A cache whose key leaves out something the value depends on
- A failure that is cached as if it were an answer, or never told to those who wait for it

**Fix pattern:** One function decides. The others ask it.

### 7. Tests That Patch The Inside

- A test that replaces a private function or a module global of the code it tests: it had no proper way in

**Fix pattern:** Give the code a parameter (a clock, a client, a path, a runner) and let the test pass its own. See "Test seams" in `docs/engineering-standards.md`, where the repository has that page.

### 8. Code That Says What It Does

- A name that says nothing (`process`, `handle`, `do_thing`)
- A function without types where the repository types its code
- A condition or a chain of lookups that needs a second reading: give its parts names
- Nesting deeper than two levels

**Fix pattern:** Rename, name the part, return early.

### 9. One Instance Fails Alone

For each part named in Step 0, ask of everything they share: *if the data of A is broken, does B still work?* Look for the mechanism, not for the principle:

- A loop over all of them that stops at the first error, so that those after it never run
- One transaction for all of them: the rollback of one discards the work of the others
- A lock, a cache or a limit whose key is wider than one of them
- A check at the start that refuses the whole service because one of them is broken
- A query for all of them that refuses because of one bad row
- Tasks started together where the first failure cancels the others

**Fix pattern:** Give each its own transaction, lock and result. Collect the failures, finish the others, then report. What cannot be separated warns loudly instead of refusing. Whether a check that protects something live refuses or warns is a person's decision: report it, do not change it in a sweep.

### 10. Documents And Commands That Drifted

- A path, a script, an option or a table that a document or a command names and that no longer exists
- A step of a runbook that a newer decision replaced and that still reads as current

**Fix pattern:** Correct the reference. Where a document describes what the code no longer does, tell the document's owner: do not guess which one is right. Never edit the text of a recorded decision to match the code: report the contradiction. A name in a dated record is history and stays.

### 11. Unsafe Handling

- A secret that reaches a log, an argument list, a URL or a commit
- A variable put unquoted into a shell line, `shell=True` with anything that is not constant
- SQL built from text that did not come from a constant
- A host key accepted on first use where the repository pins them

**Fix pattern:** Use parameters, quotes or an argument list. A secret that is really exposed is reported to a person at once. Do not rotate it and do not rewrite history in a sweep. `/bulk-security` is the full audit.

### 12. Failures Nobody Hears Of

- `|| true` or `2>/dev/null` on a command whose failure should stop the run
- An `except` or a `catch` that neither raises nor records
- The exit code of a program that nobody reads; a pipeline without `set -o pipefail`
- A comparison of floats or of times that is right only for the values seen so far

**Fix pattern:** Fail with the name of the object, the expected and the observed value. An exception on purpose says why on its line. Never widen a tolerance to make a check pass.

### 13. Exceptions That Have Expired

- A way around a rule, a switch or an exemption whose date has passed or whose condition is met

**Fix pattern:** Remove it in its own pull request, and name what created it and what shows that its condition is met. One that is past its date but still needed is a finding for its owner: do not delete it.

### 14. Tests That Are Slow Or Change Their Mind

- Real time in a test: `sleep`, the clock of the machine, random values without a seed, the network
- A test that passes alone and fails beside others: state that is not reset
- The slowest test files, by the repository's own measurements where it keeps them

**Fix pattern:** Pass in a clock, a seed or a fake. Reset the state in a fixture. Split a slow file. Never skip a test, weaken an assertion or raise a time limit.

### 15. Dependencies

- A package with a known vulnerability
- A package nobody uses, two packages for one purpose, a production image that takes whatever version is newest

**Fix pattern:** Raise the version within the range the repository accepts, in its own pull request, and name the advisory. A new major version is reported with what it would change, not forced.

## How To Execute

### Step 1 — Scan

Run this yourself, not in agents, from the repository root, with the two folders of Step 0. It lists candidates, not findings: an agent reads each one before changing it.

```bash
SOURCE=<folder of the application code>
TESTS=<folder of its tests>
incomplete=0
gap() { echo "SCAN INCOMPLETE: $*" >&2; incomplete=1; }
# look <what> <git grep arguments>: exit 1 of git grep means "nothing found", anything above it "could not search".
look() {
  echo "== $1"; shift
  git grep -nE "$@" || [ $? -eq 1 ] || gap "git grep $*"
}
for folder in "$SOURCE" "$TESTS"; do [ -d "$folder" ] || gap "$folder is no folder of this repository"; done

echo "== 3. modules no test names"
find "$SOURCE" -mindepth 1 -maxdepth 1 -type d ! -name '__pycache__' ! -name '.*' | sort | while read -r module; do
  git grep -qwF -e "$(basename "$module")" -- "$TESTS" || echo "$module"
done

echo "== 4. names nothing uses"
if [ -f scripts/unused_names.py ]; then
  python3 scripts/unused_names.py --base "$(git rev-list --max-parents=0 HEAD | tail -1)" --seconds 600 || gap "unused_names.py exited $?"
else
  gap "scripts/unused_names.py is not here: use the tool of this language, or report check 4 as not measured"
fi

look "3. skipped tests" -e 'pytest\.skip\(|mark\.(skip|skipif|xfail)|(it|test|describe)\.skip\(' -- "$TESTS"
look "7. tests that patch the inside" -e "(setattr|patch|patch\.object)\(.*[\"'.]_[a-z]" -- "$TESTS"
look "11. shell and SQL from text" -e "shell=True|os\.system\(|f[\"'](SELECT|INSERT|UPDATE|DELETE) " -- "$SOURCE" scripts
look "12. swallowed failures" -e '\|\| true|2>/dev/null|except( Exception)?:[[:space:]]*$|catch[[:space:]]*(\([a-z]*\))?[[:space:]]*\{[[:space:]]*\}' -- "$SOURCE" scripts
look "13. exceptions with an end" -i -e 'one-off|owed until|tonight only|until 20[0-9]{2}-[0-9]{2}-[0-9]{2}' -- "$SOURCE" "$TESTS" scripts
look "14. real time and chance in tests" -e 'time\.sleep\(|datetime\.now\(\)|time\.time\(\)|random\.(random|choice|randint)\(|Math\.random\(' -- "$TESTS"

echo "== 10. paths a document names and that are gone"
git grep -ohE '`[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.(md|py|sh|ts|tsx|js|yml|yaml|json)`' -- '*.md' | tr -d '`' | sort -u |
  while read -r cited; do [ -e "$cited" ] || echo "$cited"; done

[ "$incomplete" -eq 0 ] || echo "SCAN INCOMPLETE: read the lines above; what was not searched is not clean" >&2
(exit "$incomplete")
```

For check 15 run the audit tool of each language the repository uses (`pip-audit`, `npm audit --omit=dev`). A tool that is not installed means "not measured", with its name, never "clean".

### Step 2 — Assign Batches

Divide all candidates into at most N batches by module, so that no two agents change one file, and start one agent per batch: fewer modules than N means fewer agents. Modules that import each other go to one agent. Write the owner beside each batch where there is an ownership map.

### Step 3 — Spawn One Agent Per Batch

Each agent gets their batch and the checks it needs. The brief opens with the header lines of the `critical` block of `docs/brief-template.md` (or of the repository's own brief template, where the Reference list of `CLAUDE.md` names one), each alone on its line, every `<...>` filled. Set the model and the effort of the launch, then append the batch and the instructions below.

```
Task class: critical
Owns PR: new: <the modules this agent cleans>
Changes: code
Handoff: 150 tool calls, PROGRESS.md in <the agent's private scratch folder>
Failure modes: <each way a change can break a module -> its guard test>
Premises: <each fact taken from another session, and the data read this turn that confirms it; or: none from another session>
Waits: foreground chunks of at most 150 s on <the whole exit condition>; never end the turn while it runs

You are an architecture clean-up agent of this repository. Claim your own worktree first, as this repository's
`CLAUDE.md` says, and work only there. Never edit, branch or commit in the shared
checkout or in <repo root from Step 0>, the folder this brief was written in.

What the modules may use of each other: <from Step 0>
What must fail alone: <from Step 0, or: nothing>

Your batch:
[list of files and candidates]

Rules:
- Read a candidate before you change it: the scan lists what may be wrong
- Do NOT change behavior or a public API, but for an expired exception (check 13) and a dependency within its range (check 15)
- Do NOT add features
- Delete a name only after a search of the whole repository for it, in strings, workflows and scripts too
- Add focused tests, no boilerplate; never skip a test, weaken an assertion or widen a tolerance
- Never edit the text of a recorded decision; report where the code contradicts it
- Report an exposed secret to a person; do not rotate it and do not rewrite history
- After each module run the lint and type-check commands from Step 0
- Commit each module independently: "Clean architecture: <module> — <what changed>"

Delivery, once, after the last commit: push the branch and open one pull request with everything in it; the pull request's CI runs the tests. A test that fails there is repaired in the same pull request.
```

An expired exception and a dependency each go in a pull request of their own: give them to one agent apart, with this brief.

### Step 4 — Verify & Report

1. See that each agent's pull request is open, and that the tests of what it changed ran and passed. Where the pull request's CI does not run them, start them on a CI machine with the command `CLAUDE.md` names.
2. Look at the skipped tests in that run: a new skip is unfinished work.
3. Report one row per module: what was wrong, what changed, what is left for its owner or for a person. Name each check that was not measured.

## Do NOT Touch

- Research scripts, recorded results and generated files
- Environment files and deployment settings
- Database migrations that were applied
- Files another session has open in a pull request
