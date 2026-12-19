---
name: check-platform-cost
description: "Use when the user asks to check platform cost, what CI costs, what AI usage costs, whether a box or server can be closed, whether on-demand is cheaper, or whether GitHub Actions would be cheaper. Runs the read-only `hstack platform-cost` measurement, reads its report, and puts every WARN recommendation to the operator as a question; it never deletes, resizes or retunes anything itself."
---

# Check Platform Cost

The fleet's cost sits in cloud boxes, CI minutes, runner utilisation, throwaway
boxes and AI usage. `hstack platform-cost` measures all of them read-only and
turns the measurements into recommendations that cite their evidence rows and
say what would prove them wrong. The full row and config reference is
`docs/platform-cost.md`.

## The one rule

**Measure the role before recommending a deletion; the tool recommends, the
operator deletes.** A box that looks like a CI box can be a trading, data or
database host. Only a box the tool measured as an idle `ci` box gets a
"delete it" recommendation, and even then you do not run the command: you put
it to the operator.

## Step 1: measure

```bash
report_dir="$(mktemp -d)"
hstack platform-cost --json "$report_dir/report.json" --markdown "$report_dir/report.md"
rc=$?
```

| Flag | Use it for |
|---|---|
| `--days N` | A window other than `platform_cost.window_days`. |
| `--sources cloud,ci,util,ai` | A subset of the collectors. `--sources ai` makes no API call. |
| `--snapshot` | Also append this run to the snapshot store, so `--evolution` can track it. |
| `--evolution` | Print the KPI evolution over the stored snapshots. Without `--snapshot` it collects nothing. |
| `--api-budget N` | gh calls one run may spend per account. |

Exit codes decide what you may say:

- `0`: the report is complete.
- `1`: the report was produced but something was not measured. Read its
  "Not measured" section and stderr, and say which collector or account is
  missing before quoting any total.
- `2`: bad arguments or config. Fix the named key; there is no report.
- `75`: the gh rate-limit headroom is below budget plus reserve. Nothing was
  collected. Do not retry in a loop: the merge gates share that limit. Wait
  for the reset, or run `--sources ai`.

## Step 2: read the report

The Markdown sections answer the operator's questions in order: 1. cost by
group; 2. can I close boxes; 3. is on-demand better; 4. hosted vs
self-hosted; 5. AI; 6. recommendations. Then "Not measured", every
`UNMEASURED` row with its reason.

- A number is quoted with its source and its instant in the display timezone.
- An `UNMEASURED` or `UNKNOWN` row is a gap, never a zero and never a pass.
  Say what would measure it (the row names it).
- A figure marked "at least" or "a lower bound" is a floor. Say so.

## Step 3: put every WARN recommendation to the operator

Recommendations are the `recommend/<rule>/<subject>` rows of the JSON report.
The rules are `idle-box`, `warm-pool`, `mac-wall`, `break-even`, `hosted`,
`rounding-waste`, `self-hosted-fee` and `ai-subscription`. Box rules are keyed
`recommend/<rule>/<fp>/<name>`, where `<fp>` is the cloud project's token
fingerprint, because two projects may each hold a box of the same name.

```bash
python3 -c 'import json, sys
for row in json.load(open(sys.argv[1]))["rows"]:
    if row["id"].startswith("recommend/") and row["status"] == "WARN":
        print(row["id"], "|", row["detail"], "|", ", ".join(row["evidence"]))' "$report_dir/report.json"
```

Every WARN recommendation is put to the operator with `AskUserQuestion`. A
deletion, a resize, a knob change and a workflow change are all the operator's
decision. Batch them into one prompt of up to four questions, then ask again
for the rest.

For each question:

- **Question:** the recommendation's own sentence, with its row id.
- **Options:** "Do it" and "Leave it", plus "Measure more first" when the row
  names a falsifier you can check (a reference that may remain, a partial span).
- **Each option's cost:** the measured saving per month as the report states
  it, what it changes for running jobs (a boot wait, a queue, a lane), and the
  falsifier ("wrong if ..."). Never round a floor up or a bound into a fact.

The text is factual. State what was measured and what was decided, and by
whom only as a fact the record shows: "min_warm was set to 2 in #N". Never
write that someone signed off on it: some fleet merge gates refuse unsigned
sign-off prose in a PR body.

`UNKNOWN` and `UNMEASURED` recommendations are not questions about acting.
List them, with what would measure each one; ask only if closing the gap needs
the operator (a token, an `ai_subscriptions` entry, a `mac_required_jobs` glob,
enabling `platform_cost.ssh`).

## Step 4: record and hand off

- Record each answer the same turn as a top-level `DECIDED: <choice>
  (operator, <date>, answered interactively)` comment on the PR or issue it
  concerns, when one exists.
- "Do it" on a deletion means: first repoint what the recommendation names (runner
  registrations, references found by `git grep -n -w <box>`), each through its
  own PR, then hand the operator the provider command the recommendation
  names. The tool and this skill never run it.
- "Do it" on a knob (`linux_runners.min_warm`, a workflow shard) is an
  ordinary PR in the repository that owns the knob.
- Run `hstack platform-cost --snapshot` after the changes land, then
  `--evolution`, to show which rows cleared.
