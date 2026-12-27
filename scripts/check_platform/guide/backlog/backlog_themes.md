| Row | Grades |
|---|---|
| `backlog_theme/<theme>` | One row for all open deferral trackers of a theme, which get no `backlog_issue/<N>` row. FAIL while no open PR closes or addresses one of them (`Refs #N` does neither), WARN otherwise. A sealed tracker counts while open. A title only like a theme tracker's keeps its own row. UNKNOWN when its comments cannot be read. No tracker, no row. Detail: `backlog_themes.py`. |
