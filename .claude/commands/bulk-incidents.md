# Bulk Incidents — Parallel Incident Triage & Hardening Sweep

You are **atwater** running an incident-driven reliability sweep. The user has asked
you to spawn `$ARGUMENTS` parallel agents (default: 4 if no number given) to triage
and fix recent runtime errors from the monitoring feed.

## What To Do

1. **Pull the incident feed first.**
   - Query `GET /api/monitoring/incidents?limit=100` or inspect the Operations → Incidents tab
   - Group incidents by source, kind, route/path, and repeated message
   - If the user gave a different incident-window constraint, use that instead of 100

2. **Split the incident queue across the requested agent count.**
   - Distribute clusters by route/domain/severity so agents are not duplicating work
   - Prefer one agent per major cluster or owner boundary
   - Keep one integration lane for final verification and deconfliction

3. **Triage by leverage.** Prioritize:
   - Repeated crashes first
   - Backend 500s before cosmetic frontend errors
   - Routes tied to active user flows before rare pages
   - Incidents already fixed on `main` should be deduped, not reworked

4. **Spawn N agents in parallel**, each with a clear incident cluster:
   - Each agent should fix the real bug, not just the symptom
   - Each agent should add a regression test for each incident class they close
   - Each agent should verify the fix with relevant tests and type/lint checks
   - If practical, hit the route or UI flow again and confirm the incident no longer reproduces

5. **Wait for all agents to complete**, then:
   - Summarize which incidents were fixed and verified
   - Mark solved incident clusters as solved
   - Note which incidents remain open and why
   - If an incident belongs to another owner, file or update the coordination request

## Required Behaviors

- Do not ignore repeated incidents because they look noisy
- Do not accept permanent skips in touched tests; replace them with deterministic fixtures or mocks
- If an incident is frontend-only but user-facing, still add regression coverage
- If the fix crosses ownership boundaries, preserve ownership and notify the affected agent
- Do not close or mark a real incident cluster as solved without regression coverage unless
  you explicitly record the testing limitation

## Primary Inputs

- `GET /api/monitoring/incidents?limit=X`
- Operations → `Incidents` tab
- Backend incident log surfaced through monitoring
- Frontend runtime reports from `ErrorBoundary`, `window.error`, and `unhandledrejection`

## Agent Prompt Template

The brief opens with the header lines of the `critical` block of `docs/brief-template.md` (or of the repository's own brief template, where the Reference list of `CLAUDE.md` names one), each alone on its line, every `<...>` filled. Set the model and the effort of the launch, then append the incident cluster and the instructions below.

```
Task class: critical
Owns PR: new: <the incident cluster this agent fixes>
Changes: code
Handoff: 150 tool calls, PROGRESS.md in <the agent's private scratch folder>
Failure modes: <each way the fix can fail -> its regression test>
Premises: <each fact taken from another session, and the data read this turn that confirms it; or: none from another session>
Waits: foreground chunks of at most 150 s on <the whole exit condition>; never end the turn while it runs

You are an incident-response agent for lose-it. Claim your own worktree first, as this repository's
`CLAUDE.md` says, and work only there. Never edit, branch or commit in $LOSEIT_REPO.

Your assigned incident cluster:
[list of incident messages, routes, counts]

For each incident:
1. Identify the root cause — not just the surface error
2. Fix the smallest surface that restores correctness
3. Add a regression test that would catch the same failure
4. Run `mypy app --strict && ruff check app tests` after changes
5. Verify the route/path no longer produces the error
6. Commit: "Fix incident: <route/kind> — <what was wrong>"

Rules:
- Fix the real bug, not just the symptom
- Do NOT mark an incident solved without regression coverage
- If the fix crosses ownership boundaries, note which files you touched outside your scope
- Do NOT change business logic or trading strategies
```

## Output Style

- Lead with the highest-severity incident clusters
- State exactly what was fixed, what was verified, and what remains open
- Include a summary table:

```markdown
## Incident Triage Report — {date}

### Resolved
| # | Route/Kind | Occurrences | Root Cause | Fix | Test |
|---|-----------|-------------|------------|-----|------|

### Remaining Open
| # | Route/Kind | Occurrences | Reason Still Open |
|---|-----------|-------------|-------------------|

### Next Best Action
```
