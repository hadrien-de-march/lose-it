# The "kpi" trigger

Read this file before you answer "kpi", and before a check-in that reports on the goal. `hstack sync` renders it from hstack's `templates/agent-rules/`: change it upstream, never here. "This block" and "this file" in a rule below mean the hstack managed block of `CLAUDE.md`, which points here.

### "kpi" trigger
- When the user says "kpi" (alone or as the whole request), treat it as this prompt, verbatim: "Report KPIs on your goal, basic numbers in a table and their evolution".
- **The KPI approach is the role's own.** The session's ROLE file (see "Session role files") holds the concrete approach: the command, the value unit, the binding resource, the capacity and the display rows. This block keeps only the method.
- **The standing programmes are in every KPI** (a reference consumer's retrospective, 2026-11-19: a ruled programme sat STALLED 35.6 h while its check failed, because no check-in ran the check and another session found the stall). Every KPI read prints `python3 scripts/standing_programmes_kpi.py`: the programmes per verdict, each STALLED one with its age and its next PR, then every FAIL. A block that reads UNREADABLE leaves the KPI incomplete, never green.
