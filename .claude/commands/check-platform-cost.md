---
description: "Measure what the platform costs (cloud boxes, CI minutes, runner utilisation, throwaway boxes, AI usage) read-only, report it, and ask the operator about every WARN recommendation."
aliases: ["platform-cost", "cost-check"]
argument-hint: "[--days N] [--sources cloud,ci,util,ai]"
---

# Check Platform Cost: measure, report, ask

Follow the `check-platform-cost` skill (`.claude/skills/check-platform-cost/SKILL.md`).
This command is its entry point. The row and config reference is `docs/platform-cost.md`.

**The tool recommends; the operator deletes.** Nothing here deletes a box,
resizes a pool, changes a knob or edits a workflow. Every such change is a
question to the operator.

## Arguments

- `--days N`: the window in days, ending now. Default: `platform_cost.window_days`.
- `--sources cloud,ci,util,ai`: a subset of the collectors. Default: all.

Pass `$ARGUMENTS` through to the CLI unchanged.

## Steps

1. **Measure.**

   ```bash
   report_dir="$(mktemp -d)"
   hstack platform-cost $ARGUMENTS --json "$report_dir/report.json" --markdown "$report_dir/report.md"
   rc=$?
   ```

   On exit `75` stop: the gh rate-limit headroom is too low and nothing was
   collected. Say when it resets; do not retry in a loop. On exit `2` fix the
   named config key. On exit `1` the report exists but has gaps: name them
   before quoting a total.

2. **Report.** Give the operator the six sections in order (cost by group; can
   I close boxes; is on-demand better; hosted vs self-hosted; AI;
   recommendations) and the "Not measured" list. Quote every number with its
   source and instant. An `UNMEASURED` or `UNKNOWN` row is a gap, never a zero.

3. **Ask.** Every `recommend/<rule>/<subject>` row with status `WARN` (box rules:
   `recommend/<rule>/<fp>/<name>`) goes to the operator through
   `AskUserQuestion`, batched up to four per prompt. Each option states the
   measured saving, what it changes for running jobs, and the row's "wrong if"
   falsifier. The wording is factual: what was measured, and what was set where
   ("min_warm was set to 2 in #N"); never a claim that someone signed off.

4. **Record.** Each answer becomes a `DECIDED: <choice>` comment on the PR or
   issue it concerns. A "do it" becomes ordinary PRs in the owning repository
   (repoint references first, then the knob or workflow change); a deletion
   ends with the provider command handed to the operator.

5. **Track.** After the changes land, `hstack platform-cost --snapshot` and then
   `hstack platform-cost --evolution` show which rows cleared.
