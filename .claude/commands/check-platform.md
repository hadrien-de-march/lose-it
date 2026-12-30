---
description: "Read-only PLATFORM board: platform cost (mirror of the platform-cost snapshot), PR lane speed under fast-platform, deploy proof speed, shard walls and branch health, each row graded against its target with an action to take now."
argument-hint: "[--section cost|ci|deploy|shards|main|host|programmes|backlog|consumers|daemons|looked_after|github|api_budget|retro] [--json] [--offline] [--live] [--prs N]"
---

# Check Platform — one board for cost, CI speed, deploy speed, shard walls and main

Reference (sections, rows, targets, configuration):
[docs/check_platform.md](../../docs/check_platform.md).

## When to use

"check platform", "platform kpi", "CI speed", "deploy speed", "shard speed", or
any question about whether the platform targets hold. It DETECTS only: it runs
no workflow, opens no window, deploys nothing and writes no issue.

## Command

```bash
scripts/check-platform $ARGUMENTS
```

- default: every section, a human table. The footer prints the GitHub calls of the run: about 100 in most
  repositories once the cached answers have expired, at most 181 in six of them (28 to 30 December 2026). A busy
  repository that deletes its merged branches needs more than 1,000 when nothing is cached, because `reviews` then
  reads one listing per reviewed head: look at the calls left (`gh api rate_limit`) before such a run. Answers are
  cached for 5 minutes in the board's state directory, so a rerun within that time costs about a dozen calls;
- `--section <name>` (repeatable): `cost`, `ci`, `deploy`, `shards`, `main`, `host`, `programmes`, `backlog`, `consumers`, `daemons`, `looked_after`, `github`, `api_budget`, `retro`,
  or a section this repository declares in `check_platform.sections`
  (`host`: the compute pool's CPU reserve, the disk runway (hours to the floor at the measured fill rate), and each actor's used against its budget from the stored measure history, FAIL when over; `backlog`: open issues without an open PR FAIL, open issues with one WARN (a theme's open deferral trackers are one row, FAIL while one of them has none), open PRs FAIL, draft PRs FAIL, a ready PR head with no CI run past `pr_no_run_bound_minutes` FAILs; `daemons`: one row per launchd unit of `check_platform.daemons`,
  read-only, a failed newest tick or a nonzero last exit FAILs; `looked_after`: main, open pull requests, issues and
  hstack version of each repository of `check_platform.responsible_for`, one with no session of its own;
  `github`: branches, artifacts, caches, runs, comments and repository size, each with its change over a day and a week;
  `api_budget`: which section spent the run's own GitHub call budget, and which rows a refused read left without an answer;
  `retro`: FAIL when the weekly retrospective stopped, or an applied finding is owed its verdict);
- `--json`: one JSON document (`rows`, `totals`, `totals_by_section`, `exit_code`);
- `--offline`: the cache only, no GitHub call; a read with no cached answer is UNKNOWN;
- `--live`: also run the production fleet reader, when `check_platform.fleet_command`
  names one. Without the flag, or without a reader, that row is NA;
- `--prs N`: merged PR heads the `ci` section samples (default 10, at most 15);
- `--open [--owner NAME]`: from the archive alone, every row that is not PASS or NA, by owner, oldest first, with its
  age; `--evolution [--runs N]`: the status counts of the last archived readings and what changed.

Exit code: `0` no FAIL and no UNKNOWN, `1` any FAIL, `2` any UNKNOWN without a
FAIL. WARN, UNMEASURED and NA do not change it.

A row that says UNREADABLE names the credential command to export in its
`ACTION:`; run that, then rerun the board.

## How to read it

- Grades: PASS, WARN, FAIL, UNKNOWN (a measurer could not answer: the row names
  the command and its error), UNMEASURED (nothing recorded yet), NA (no target
  applies now, or the row is informational).
- Every row that is not PASS or NA prints `ACTION:`, a step to take now.
- `TOTAL  FAIL n | UNKNOWN n | WARN n | UNMEASURED n | PASS n | NA n | total n`
  is the line the "kpi" trigger reports, with one such line per section above it.
- Report times as the board prints them: they are already in the configured zone.
- Report every row that is not PASS or NA with its `ACTION:`. Do not fix one
  silently and do not run the dispatch an action names unless you were asked to.

## The consumers section

Two rows per repository graded: `consumer_up_to_date/<name>` (its `hstack_version`
against hstack's newest release tag) and `consumer_innovations/<name>` (its own
functions whose names hstack lacks). Hstack's board grades each consumer it lists
(`check_platform.consumers`); every other board grades itself against the trusted
hstack source, and counts its innovations without a grade (NA): their WARN is on
hstack's board. A WARN names the sync to run or the files to centralize in hstack
(or to list in `innovation_exclude` when they are domain code).
Files hstack once shipped and retired are not innovations: the pin row names them ("N retired
hstack files still present") and is a WARN until they are removed.

## The cost section never measures

`cost` only READS the platform-cost snapshot store. A measurement (`hstack
platform-cost`, the `/check-platform-cost` command) spends most of an hour's
GitHub call budget, so never run one to refresh this board: the operator
decides when to measure, or the weekly timer does. An absent or old snapshot is
reported as such.
