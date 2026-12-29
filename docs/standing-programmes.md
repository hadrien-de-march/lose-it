# Standing programmes: ruled plans never stall

OPERATOR RULING 2026-11-14 ~12:58 Paris: a deploy is possible at any time and never breaks production,
and the plan that delivers it does not stall again. That ruled seven-PR plan had stalled for 11 hours
after its first PR, and an agent answered "can we deploy at any moment?" from scratch instead of from
the plan. Ruled at 13:10 Paris: a rule and a check, the rule in the managed CLAUDE.md block ("Ruled
programmes never stall") and a check that goes red when a plan has unbuilt PRs and nothing in flight.

A **standing programme** is a plan the operator ruled: several PRs toward one outcome. Until the plan
is done, an agent or a PR is in flight on it at every check-in, and a merged PR launches the next one
in the same turn.

## Where plan files live

The base branch's `.hstack.yaml` names them, so a PR cannot hide its own plan from the check:

```yaml
standing_programmes:
  plan_globs: ["docs/plans/*.md"]   # the default when the block or the key is absent
```

Each entry is a glob relative to the repository root. The check reads the knob from
`origin/<base>:.hstack.yaml`, never from the worktree, and reads the plan files themselves from the
same base ref (`--base-ref`, default `origin/main`; hstack#5218): a checkout behind its base, or a
branch's own plan edits, never change a verdict meant to describe the base. A base ref it cannot read
is unreadable input naming the ref, never a fall back to the checkout. `--working-tree` grades the
checkout's plan files instead, the globs still coming from the base: CI's `quality` job and the
pre-push preflight pass it, so a PR that edits a header is validated on what it proposes.

## The header

A plan file opens with a YAML front matter carrying one `programme` key. The prose of the plan follows
it unchanged.

```yaml
---
programme:
  id: zero-disruption-deploys          # lowercase letters, digits and dashes
  ruling: "OPERATOR RULING 2026-11-14 ~12:58 Paris"   # where the ruling is recorded
  ruled: 2026-11-14                    # ISO date of the ruling
  status: open                         # open | done | paused-by-operator
  prs:
    - {id: 1, title: "lock the deploy entry point", state: merged, pr: 812}
    - {id: 2, title: "drain before restart", state: open, pr: 815}
    - {id: 3, title: "health-gated cutover", state: todo}
    - {id: 4, title: "multi-region", state: deferred, until: "a second region is bought",
       ruling: "DECIDED: on #820"}
    - {id: O1, title: "nightly replica rehearsal", state: operational,
       evidence: {workflow: rehearse.yml, max_age_hours: 30}}
  in_flight: {agent: "builder of PR 3", at: "2026-11-14T13:20:00+01:00"}   # optional
---
```

| Field | Rule |
|---|---|
| `id` | required, matches `[a-z0-9][a-z0-9-]*` |
| `ruling` | required, non-empty: the ruling reference (an `OPERATOR RULING` line, an issue, a `DECIDED:` comment) |
| `ruled` | required ISO date |
| `status` | `open`, `done` (every PR `merged` or `dropped`) or `paused-by-operator` (then `paused` names the ruling that paused it) |
| `prs[]` | non-empty; each has a unique `id`, a `title` and a `state`: `todo`, `building`, `open`, `merged`, `dropped`, `deferred` or `operational`; `pr` (the PR number in this repository) is required in `open` and `merged` |
| `prs[].evidence` | required in state `operational`, refused in any other: exactly one of `path` (a repo-relative run record), `workflow` (a GitHub Actions workflow file) or `reader` (a reader the consumer declares, with its `match` pattern), and `max_age_hours` (a positive number) |
| `prs[].until`, `prs[].ruling` | both required in state `deferred`, refused in any other state: `until` names the trigger (below), `ruling` links the `DECIDED:` comment that deferred the row |
| `in_flight` | optional; `agent` (who is building) and `at` (an ISO date-time with a UTC offset, refreshed at each step) |

## The shape: a builder brief names the shape it builds

A plan may declare its shape beside the `programme` block, so that no builder is briefed for a shape that was
withdrawn:

```yaml
plan_shape:
  current: gated-gap                       # the shape the latest ruling keeps (quote ids YAML reads as booleans: "off")
  ruling: "DECIDED #123, comment 456"      # where that shape was ruled
  rows: {gated-gap: [P1, G1], lever-h: [H1]}   # every programme.prs row, filed under exactly one shape
```

A brief with `Programme: <id>[/<row>]` whose plan declares `plan_shape` also carries `Shape: <shape id>`; the subagent
brief lint (`scripts/brief_lint.py`, `agent_rules.brief_lint_mode`, warn by default) names a `Shape:` that is not
`current`, a row filed under another shape or `dropped`, and a malformed `plan_shape`. The shape is read only from these
fields, never from prose. A plan with no `plan_shape` is never a defect, and a brief with no `Programme:` line reads no
plan.

## The owner: whose programme is it

A stalled programme nobody owns is picked up by nobody (a consumer's board once read 9 of 24 programmes
STALLED for up to 94 h with no owner). A plan declares who drives it, beside the `programme` block or inside it:

```yaml
---
owner: execution          # the room member that drives it; never inferred from the plan's prose
hstack_rows: [H1]         # optional: rows whose PRs are built in the hstack repository
programme:
  id: ...
```

| Field | Rule |
|---|---|
| `owner` | a non-empty name, top level or inside `programme:` (the same value if both). A programme that is not `done` and declares none reads `no owner declared`, naming the plan |
| `hstack_rows` | a non-empty list of row ids the plan has. While one is `todo`, `building` or `operational`, an OPEN PR of `standing_programmes.hstack_repo` whose body carries `Programme: <id>` keeps the programme in flight |

Knobs, read from the base `.hstack.yaml` like `plan_globs`:

```yaml
standing_programmes:
  owner_required: warn          # warn (default) | fail | off: the level of "no owner declared"
  owners: [execution, strategy] # optional: the allowed names (room members); another name FAILs at any level
  hstack_repo: "<owner>/<repo>" # optional: where `hstack_rows` PRs live; unset, hstack_rows count nothing and a stall says so
  evidence_readers:             # optional: name -> command, for `evidence: {reader: <name>, match: ...}` rows
    research_jobs: "python3 scripts/research_jobs_latest.py"
```

`owner_required` defaults to `warn` for one release so a consumer's board does not turn red at sync; set `fail` once
every plan declares an owner. A STALLED line, in the check and in the KPI block, ends with `owner <name>` or
`owner NONE DECLARED`. `--hstack-open-prs-file` injects the other repository's `gh pr list --json number,body` output.
In the hstack repository itself `hstack_repo` is unset and `hstack_rows` is a no-op.

## The check

`python3 scripts/check_standing_programmes.py` reads every plan file the knob matches.

* An **open** programme with a PR in `todo` or `building` **fails** unless something is in flight:
  a planned PR in state `open` that is OPEN on GitHub, an OPEN PR whose body carries the programme
  marker (below), or an `in_flight` declaration younger than the TTL. The TTL is 6 hours (`--ttl-hours`): half the 11-hour stall behind the ruling, and longer
  than the step cadence at which a live agent refreshes `at`.
* A PR declared `open` that GitHub does not list as open fails: the header claims work in flight that
  is not.
* A `deferred` row is a PR the operator deferred (hstack#4942). It is not unbuilt, so it never makes
  its programme STALLED while its trigger is unmet; the programme's first line names it (`; deferred: 4 until '...'`)
  at every run, whether that line is OK or a FAIL for another row. A `ruling` must be text. `until` is one of:
  - an ISO date (`2026-12-15`, or `"20261215"` quoted): met from that day, in UTC;
  - an ISO date-time with a UTC offset (`"2026-12-15T09:00:00+01:00"`): met once reached;
  - the trigger in words (`"a second region is bought"`): never met by the check, people judge it.

  A met trigger fails, naming the row: move it to `todo`, or record a new ruling and a new `until`.
  An unreadable trigger fails too: a value that starts like a date (blanks around it ignored) and does
  not parse, a date-time without an offset or with an offset past `:59` (`+00:99`), or anything that
  is not a string or a date (`0` and `false` included: they are supplied, not missing). A `deferred`
  row without `until` or `ruling` is a bad header field, naming the row. A `done` programme cannot
  keep a `deferred` row. Triggers are graded online only, like the stall, and they are graded in a
  `paused-by-operator` programme too (its stall is not). An unquoted date that is no real day
  (`until: 2026-13-40`) is unreadable, never a parser crash, and it is no text either (`ruling:
  2026-13-40` fails). A malformed explicit `!!timestamp` is invalid YAML, naming the file and line.
* An `operational` row is work that runs rather than a PR to build: a job, a recurring operation, a
  staged move done by hand (a consumer's retro finding, 2026-11-20: a plan whose last rows were a runner move and a box deletion
  read STALLED for days, because only PRs and a hand-written `in_flight` counted). It is unfinished like
  `todo`, and it keeps the programme in flight only while its `evidence` is fresh, measured by the check
  itself, never written by hand:
  - `path`: the newest commit on the graded ref (the base, or `HEAD` with `--working-tree`) that touches
    that path, a run record the job or the operator's step commits;
  - `workflow`: the newest successful run of that workflow (`gh run list --status success`), a timer's last fire;
  - `reader` (hstack#6208): a command the consumer declares in `standing_programmes.evidence_readers` of the base
    `.hstack.yaml`, for a job the repository cannot see (a long research run). The row reads
    `evidence: {reader: research_jobs, match: "instant-gotobi*", max_age_hours: 12}`. The check runs the command from
    the repository root with `match` as its one extra argument (60 s timeout), and the command prints ONE JSON line,
    the newest matching job: `{"state": "running" | "finished" | "failed", "at": "<ISO instant with UTC offset>",
    "id": "<job id>"}`. `running` is fresh now (`at` may be absent); `finished` is fresh while `at` is within
    `max_age_hours`; `failed` is never fresh and the STALLED line says the newest job failed. A reader that is not
    declared, cannot start, exits non-zero, times out or prints anything else FAILs naming the reader and the
    cause, and never counts. hstack ships only this mechanism; each consumer supplies its own command.

  Evidence older than `max_age_hours` does not count, and the STALLED line names it
  (`; operational with no fresh evidence: O1 workflow 'rehearse.yml' last 31.0 h ago, ...`). Evidence the
  check cannot read (no commit touches the path, no successful run, a `gh` failure) or that reads from the
  future FAILs naming the row, and never counts. A `done` programme cannot keep an `operational` row: record
  it `merged` (with the PR that records it) or `dropped` when the operation ends.
* An open programme whose PRs are all `merged` or `dropped` is a WARN: set `status: done`.
* A plan file with no header is reported (`NOHEADER`), never graded: it cannot be checked.
* A field that departs from the table fails, naming the file and the field. Front matter that is not
  valid YAML, or that never closes, is unreadable.

`--offline` validates the headers only and never calls `gh`; `--open-prs 812,815` injects open PR
numbers (no bodies, so no markers) and `--open-prs-file listing.json` injects a saved
`gh pr list --json number,body`. The check lives with its sibling `standing_programmes_prs.py` (the
open-PR listing, the marker parser and the `deferred` trigger), which ships beside it. Exit codes: 0 ok, 1 findings, 2 unreadable input (PyYAML missing, bad YAML, an unreadable base
config, a `gh` failure).

## The KPI block: a stall shows in every KPI

A consumer's retrospective (2026-11-19) found a ruled programme STALLED for 35.6 hours while the check
failed it: no check-in ran the check, and another session found the stall. So every KPI read prints the
programmes too (the "kpi" trigger of the managed rules):

```
python3 scripts/standing_programmes_kpi.py            # the block, as text
python3 scripts/standing_programmes_kpi.py --json     # read, stalled, failed, lines
```

It grades the plan files of the base ref (`--base-ref`, default `origin/main`) with the check's own
functions, so the two never disagree on a verdict, and adds what the check does not print:

* a count line, `standing programmes at origin/main (N plan headers, check_standing_programmes): S STALLED, F FAIL, W WARN, K OK`;
* one line per STALLED programme, oldest first, with its age and its next unbuilt row. The age runs from the
  later of its `in_flight.at` stamp and the last commit on the base ref that touched its plan file; a
  programme with neither says so. The check's other findings on that plan follow, indented;
* one line per programme that FAILs for another reason (a bad header field, a closed PR still declared open);
* a goal count line last, `<FAIL|WARN|OK> open programmes N of M; stalled k: <id> (<owner>, <hours> h)`: FAIL when
  any programme is stalled or failing, WARN while any is open (an unfinished programme is never silent), OK when none
  is open. The JSON output carries it as `goal_line` and one entry per plan as `programmes` (id, path, level, status,
  owner, merged, total, next, readable).

Where the `deploy_evidence` group is on, `scripts/check-platform` turns the same block into one row per programme,
`programme/<id>`: WARN while open and moving, FAIL when stalled, NA when done or paused, UNKNOWN for a header it cannot
read, plus `programmes_goal` for the goal line (`docs/check_platform.md`, section `programmes`). `programmes_in_flight`
stays as the aggregate verdict of the check, so tooling that greps it keeps working.

A read that fails (`git` or `gh` exits non-zero or cannot start, an unreadable plan) prints one
`standing programmes: UNREADABLE <cause>` line and exits 2: a KPI that could not grade the programmes is
never a clean one. Exit codes: 0 nothing STALLED or FAIL, 1 one is, 2 unreadable. `--open-prs-file` and
`--now` inject the open-PR listing and the instant, as for the check. The script ships beside the check.

## The PR marker: an open PR keeps the programme in flight

A plan file on `main` cannot say that the PR a builder opened a minute ago exists. Without a marker, the
normal sequence (PR k lands, the builder opens PR k+1) reads as a stall until a second PR edits the
plan. So an open PR names its programme in its own body, and the check counts it.

**A builder writes one line in the body of every PR of a ruled plan:**

```
Programme: zero-disruption-deploys
Programme: zero-disruption-deploys/3
```

The first form names the plan header's `programme.id`; the second also names the planned row
(`prs[].id`): while the PR is open the check counts the programme either way, and once it MERGES the row
form marks that row built (below).

* The line is matched whole, alone on its line, with a capital-P `Programme:` key. Prose that merely
  mentions a programme ("part of the Programme: see the plan"), an indented line or a lower-case
  `programme:` is not a marker.
* An OPEN PR with the marker counts as in flight for that programme; the grade names it
  (`in flight: #901 (its body names the programme)`). A PR naming another id does not count, and a
  closed or merged PR does not count (the check lists open PRs only).
* A line that starts with `Programme:` and does not parse (`Programme: Zero Disruption`, a missing id) is
  ignored and named in the report as `MALFORMED ... PR #<n>: ignored programme marker ...`. It never
  fails the check; the PR simply does not count.
* The `open` and `merged` row states keep working as before, so a plan that edits its header per PR
  needs no marker; the marker is what spares a plan edit per state change.

### A merged PR with `Programme: <id>/<row>` built that row

A builder often merges row k without editing the plan, which then still reads `building` or `todo` and the
programme reads STALLED although the row landed (a consumer counted three such false stalls on one day). So the
check also reads the MERGED PRs whose body carries `Programme: <id>/<row>`:

* A `todo` or `building` row that a merged PR names is built: it no longer counts as unbuilt, and the check prints
  one `WARN ... plan row stale: <id>/<row> merged as #<N>: record the row merged (pr: <N>) in the plan, or write in
  the row what it left to do` instead of STALLED. The rows after it are graded as before, so the programme still
  stalls when its NEXT row has nothing in flight. `standing_programmes_kpi.py` prints the same WARN line, as it does
  every other WARN (a programme with no owner, for example): the first 10, then how many are not shown and on which
  programmes.
* **A row written since that merge is not stale.** The plan then already takes the PR into account: the row says
  what the PR left to do, or its id names new work (`release-next` after a release). The row counts as unbuilt
  again, so its programme can read STALLED where it had a WARN. The check compares commits, not times: `git blame`
  of the row's lines on the graded ref names a commit that comes after the PR's merge commit. It follows first
  parents, so a repository that merges without squashing reads the same.
  * When the row was last written by that PR itself, the PR built it (the WARN stays), unless the PR changed nothing
    but plan files: such a PR records the plan and builds nothing.
  * When the history cannot answer (a shallow clone, a merge the clone has not fetched, a saved listing without
    `mergeCommit`, no git), the WARN stays and says why.
  * What this cannot see: a row whose text was edited after its last PR while its state was forgotten. It reads
    unbuilt, not stale.
* Only an exact match counts: the same `programme.id`, the same row id, the line alone and whole. A PR closed
  unmerged or still open never marks a row; a `Programme: <id>` line without a row marks none.
* Rows in other states keep their own grading (`open`, `deferred` and `operational` rows are not marked).
* The merged PRs come from ONE search per repository, newest first, at most 500 PRs (so at most 5 GraphQL
  pages), made only when the check reads the open PRs from `gh` too:

  ```
  gh pr list --state merged --search 'Programme in:body sort:created-desc' --limit 500 --json number,body,state,mergeCommit
  ```

  `--merged-prs-file` takes a listing saved with exactly that command and replaces the search in every mode,
  alone or beside a saved open-PR listing, in the check and in the KPI script (a listing saved without
  `--state merged` holds open PRs, which never mark a row). A failed search is UNREADABLE (exit 2), never a
  green verdict.

## Keeping a header true

* Launching the builder of the next PR: set its `state: building` and stamp `in_flight` with the agent
  and the time.
* Opening that PR: put `Programme: <id>` in its body (the check then counts it with no plan edit), and
  `state: open`, `pr: <number>` in the header when the plan is next edited.
* Merging it: `state: merged`, and launch the next PR's builder in the same turn.
* The operator pausing or dropping work: `status: paused-by-operator` with `paused`, or `state: dropped`
  on the PR; an agent never pauses a programme on its own.
* An operation in progress: `state: operational` with its `evidence`; when it ends, `merged` (the PR that
  records it) or `dropped`.
* The operator deferring one PR: `state: deferred` with `until` (its trigger) and `ruling` (the
  `DECIDED:` comment); when the trigger is met, back to `todo` and launch its builder.
