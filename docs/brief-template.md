# Subagent brief templates

Read this file before you launch a subagent. `hstack sync` renders it from hstack's `templates/agent-rules/`: change it upstream, never here. The rules behind the lines are in the "Subagent launches" section of `CLAUDE.md`.

One block per task class. Copy the block of the launch's class and fill every `<...>`. A header line is `<Key>: <value>`, alone on its line, each key once, its value on that same line. `scripts/brief_lint.py` checks those lines on every Agent launch, and warns or refuses as `agent_rules.brief_lint_mode` says; `python3 scripts/brief_lint.py --model <model> <brief file>` checks a brief before its launch.

| Key | Needed by | Value |
|---|---|---|
| `Task class:` | all | `critical`, `investigation` or `mechanical` |
| `Handoff:` | all | `<N> tool calls, PROGRESS.md in <folder>`, N at most 150 |
| `Waits:` | all | one of the two forms of "Subagent launches", with the exit condition; never Monitor |
| `Owns PR:` | critical | `#<N>` for an existing PR, or `new: <scope>` |
| `Changes:` | critical | `code`; a `docs` or `none` run belongs to another class |
| `Failure modes:` | critical | each mode the work must survive, with its guard test |
| `Scope:` | investigation | the one question, or the one PR |
| `Runbook:` | mechanical | the commands, in order |
| `Programme:` | a row of a ruled plan | `<programme id>/<row id>` |
| `Shape:` | a row of a plan that declares `plan_shape` | the plan's current shape id |
| `Premises:` | critical, investigation | the data that confirms each fact taken from another session, read this turn |

## critical

Code reviewed before it merges, or a change of an operator ruling. The strongest tier: "Subagent launches" says which model and effort to start with.

```text
Task class: critical
Owns PR: new: <the one PR's scope>
Changes: code
Handoff: 150 tool calls, PROGRESS.md in <private scratch folder>, local commits as you go; the next PR is a new agent
Failure modes: <stale head | partial write | second caller | ...> -> <the guard test of each>
Premises: <each fact taken from another session, and the data read this turn that confirms it; or: none from another session>
Waits: foreground chunks of at most 150 s on <the merge gate in force: the verdict and whatever else gates the merge>; never end the turn while it runs
Before the one push: lint, type check, size caps and generators; the tests run on the CI runners.
Do NOT: change the branch of the shared checkout, merge or push or dispatch anything not named here, stash, or kill by name.
Report: compact; PR number, head SHA, verdict, and what is left.
```

`Owns PR: #<N>` is for a PR no live owner holds: read `python3 scripts/pr-writer-lease.py status <N>` and `python3 scripts/pr_ownership_cli.py <N>` first.

## investigation

Read-only research, audit, census or measurement. A mid model at medium effort. A docs PR also takes this class, with `Changes: docs`.

```text
Task class: investigation
Scope: <the one question or the one PR this run answers; nothing else>
Handoff: 100 tool calls, PROGRESS.md in <private scratch folder>, with what is measured so far
Premises: <each fact taken from another session, and the data read this turn that confirms it; or: none from another session>
Waits: foreground chunks of at most 150 s on <the whole exit condition>; never end the turn while it runs
Do NOT: edit a file outside the scratch folder (with `Changes: docs`, except the documentation named here, in your own worktree), or run anything on production but the read-only commands named here.
Report: compact; each figure tagged measured or judged, with the command that measured it.
```

An agent that generates job scripts runs each one once before it queues the batch, on the smallest scope and with only `HOME` and `PATH` set (`env -i HOME="$HOME" PATH="$PATH" bash <script>`): a script that leans on the session's environment then fails before the queue, not in it.

## mechanical

Merge waits, cleanup, report tables, PR mechanics: what a shell script cannot do alone. The cheapest model at low effort.

```text
Task class: mechanical
Runbook: <the exact commands, in order, with the success line each must print>
Handoff: 60 tool calls, PROGRESS.md in <private scratch folder>, one line per step done
Waits: foreground chunks of at most 150 s on <the whole exit condition>; never end the turn while it runs
Do NOT: decide anything; on an output the runbook does not name, stop and report it word for word.
Report: one line per step, done or the exact error.
```

## What the lint only warns about

These never refuse a launch, in any mode; `brief_lint_mode: off` silences them with the rest. Each has its switch in `.hstack.yaml`:

```yaml
agent_rules:
  brief_lint_warnings:
    effort_floor: medium   # off | medium (default) | high
    docs_scope: on
    estimate: on
    plan: on
```

| Switch | Warned | What ends the warning |
|---|---|---|
| `effort_floor` | a `critical` brief, or `Changes: code` under any class, launched below that effort | the launch's effort at the floor or above. With the floor at `high`, a launch at medium passes with the line `Effort override: one-file fix in <path>` |
| `docs_scope` | a `critical` brief with `Changes: code` whose `Owns PR:` scope opens as a docs or ledger PR | the investigation class with `Changes: docs`, or a scope that opens with the code |
| `estimate` | nothing here: it needs the `retro` group | - |
| `plan` | a `Programme:` line that no plan file declares (`standing_programmes.plan_globs`, default `docs/plans/*.md`, read in the checkout), a plan that cannot be read, a row the plan lacks or has `dropped`, and, for a plan outside `docs/plans/`, a `Shape:` it does not keep | a programme id and a row the plan keeps |

A line quoted in a fenced block counts for none of these four. `python3 scripts/brief_lint.py --model <model> --effort <effort> <brief file>` shows them before the launch.

## Premises are checked, never relayed

- **A weekday is computed, never written from memory.** Before a message, a plan, a brief or a comment names a weekday beside a date, compute it in the operator's time zone: `TZ=<zone> date +%A` for today, `python3 -c "import datetime; print(datetime.date(2026, 12, 7).strftime('%A'))"` for another date. The brief lint names a weekday of a brief that does not fall on its date (`scripts/brief_lint_weekday.py`); messages and plans have no such check.
- **Another session's statement is a premise to check, not a fact.** Before you change a trigger, a dependency or a job because another session said so, read in the same turn the data its statement names: the last record of a capture, the modification time of a file, the final line of a run. A job was once pointed at a data set on another session's word; it failed twice before the change was reverted, because the set ended before the day it was said to cover.
- **The brief says what was read.** `Premises:` gives, for each such fact, what was read, where, and what it showed; `none from another session` when there is none. It is free text: no lint judges it.
