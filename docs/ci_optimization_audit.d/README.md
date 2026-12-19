# `docs/ci_optimization_audit.d/` — per-PR CI-audit fragments

Every `/accelerate-ci` pass records what it measured. PRs add **one
fragment file per entry** here instead of appending to
`docs/ci_optimization_audit.md` directly.

## Why fragments

The audit is append-only and every CI PR appended to the *same*
sections of the *same* file — so any two in-flight CI PRs collided on
the same line range, and the second one to push paid a conflict
resolution. Fragments give each PR its own file -> no conflicts.

This is the same structure as `changelog.d/` and
`coordination/current_actions.d/`; the reasoning is identical.

## File naming

```
docs/ci_optimization_audit.d/<short-slug>.<section>.md
```

- `<short-slug>` — short kebab-case, conventionally `<pr-number>-<topic>`
  (e.g. `1547-local-gate-semaphore`).
- `<section>` — where the body is folded on collection:

| `<section>` | Folded into | Body shape |
|---|---|---|
| `bottleneck` | `## Known bottlenecks` | markdown table row(s) |
| `tried` | `## Tried & measured` | a `### <date> - <change>` block |
| `dropped` | `## Dropped during review` | markdown table row(s) |
| `finding` | end of the document | a self-contained `## ` section |

The body shape is **validated**, not assumed. Prose appended to a
markdown table silently ends the table, which would drop entries out
of the rendered landmine list — so `--check` refuses a `dropped` or
`bottleneck` body whose lines are not table rows, and refuses a
`tried`/`finding` body that does not open with its heading level.

How **wide** a row may be is checked at `--collect`, against the live
destination table — every repo keeps its own audit, so the width is read
from the document's own table header, never assumed. A row with MORE
cells than that header is refused before anything is written, because
GFM silently discards the surplus cells. An unescaped `|` inside a cell
is the usual cause; write it as `\|`.

A typo in the section (e.g. `.drop.md` instead of `.dropped.md`) would
silently drop the entry, so CI runs `--check` to catch it.

## Which section to use

- **An idea you tried and measured** (kept or reverted) -> `tried`.
  Include run IDs and old-vs-new medians; that is what makes the entry
  re-checkable later.
- **An idea rejected during review** -> `dropped`. This is the landmine
  list `/accelerate-ci` Step 0 makes mandatory reading; an idea not
  written down here gets re-litigated.
- **A newly identified or re-classified constraint** -> `bottleneck`.
- **A standalone investigation or fresh measurement pass** -> `finding`.

## Lifecycle

1. **PR author / agent** drops a fragment file here.
2. **CI** runs `python3 scripts/ci_audit_fragments.py --check` on every
   PR.
3. **The next reader** (`/accelerate-ci` Step 0) reads
   `docs/ci_optimization_audit.md` *and* the pending fragments —
   `python3 scripts/ci_audit_fragments.py --list` enumerates them —
   so an uncollected landmine is never invisible.
4. **A maintenance/release pass** runs
   `python3 scripts/ci_audit_fragments.py --collect`, which folds every
   fragment into the audit document under its section and deletes the
   consumed files.

## Quick reference

```bash
# Validate every fragment (CI uses this).
python3 scripts/ci_audit_fragments.py --check

# See what is pending but not yet folded into the audit.
python3 scripts/ci_audit_fragments.py --list

# Fold fragments into docs/ci_optimization_audit.md.
python3 scripts/ci_audit_fragments.py --collect

# Override paths for one-off testing.
python3 scripts/ci_audit_fragments.py --collect \
    --audit /tmp/audit.md \
    --fragments-dir /tmp/audit.d
```

## Example

`docs/ci_optimization_audit.d/1234-drop-parallel-lanes.dropped.md`:

```markdown
| Split the test lane into 4 parallel jobs | The runners share one host; 4 lanes at `-n auto` oversubscribed the box and the median rose from 190s to 275s. | 2026-01-31 |
```
