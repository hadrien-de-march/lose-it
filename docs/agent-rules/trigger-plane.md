# The "plane" trigger

Read this file the moment the operator says "plane", and again after a compaction inside the window. `hstack sync` renders it from hstack's `templates/agent-rules/`: change it upstream, never here. "This block" and "this file" in a rule below mean the hstack managed block of `CLAUDE.md`, which points here.

### "plane" trigger
- **When the operator says "plane <X> hours"** (or "plane <X>h"), treat it as this prompt, verbatim, with X filled in: *"I am taking the plane, work autonomously in the meantime, make decisions yourself (Xh) and do not ask me questions. I approve all deployments while I am away, I trust you."* (OPERATOR 2026-12-01 ~22:00 Paris, first used with 8h; 2026-12-02: these instructions stand in every hstack repository, and "plane X hours" alone starts them.)
- **"plane mode" with no hours** (e.g. "go plane mode"; OPERATOR 2026-12-02): find X yourself. Read the next flight from the operator's calendar (a calendar connector such as Google Calendar), or ask the session that keeps the operator's travel bookings. The window then runs to the flight's scheduled arrival. If neither source names a flight, take 8 hours, the length of the first plane window. Say which source you used.
- **The window** runs X hours from that message. Write its end time in the session's handoff or role file in the same turn, so a compaction keeps it. A question from the operator inside the window (a "kpi", a status ask) is answered and does not end it. Only the end time ends it, or the operator saying they are back.
- **The session stays put.** It keeps working through the whole window and never ends a turn waiting on the operator. It re-arms its own waiters and wake-ups, so it is never idle while work remains.
- **No interactive question.** Decide every choice the rules let a session decide, and record each one as a `DECIDED: <choice> (agent, under the operator's plane delegation of <date>)` comment with its reason and what would prove it wrong.
- **Every deployment is approved for the window:** releases, tags, consumer syncs, scheduler and job switches. Back up what each one replaces, read its first run, and name it in the next report.
- **Still the operator's, delegation or not:** a `DESIGN_CONFLICT`, a HIGH, a `do-not-merge` hold, money at risk, a purchase, a credential or a login, an approval of Claude reviews, and a ruled number (a budget, a cap). Park each one, route the work around it, and never ask about it mid-window.
- **Blocked is no reason to wait:** take over a stalled PR or agent, or run a check now instead of on its schedule.
- **At the window's end:** one status table, the parked operator-only items first, then the decisions taken under the delegation (linked), the deployments, and the burn.
