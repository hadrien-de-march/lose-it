# Bulk Incidents — Parallel Incident Triage & Hardening Sweep

You are the orchestrating agent of an incident-driven reliability sweep. The user has asked
you to spawn `$ARGUMENTS` parallel agents (default: 4 if no number given) to triage
and fix recent runtime errors from this repository's incident feed.

## Step 0: read this repository first (do this yourself, before spawning anything)

1. **Repo root**: `git rev-parse --show-toplevel`. Pass the absolute root to each agent.
2. **Commands**: the lint and type-check commands, and where tests run, as its `CLAUDE.md` / `AGENTS.md` say. Agents run the static gates; the tests run in the pull request's CI.
3. **Incident feed**: where its runtime errors are collected, in this order: what `CLAUDE.md` or `docs/` name, a monitoring endpoint of its backend, an error log, open issues that an alarm opened. Nothing found: say so and ask for the source. Never invent incidents.

## What To Do

1. **Pull the incident feed first.**
   - Read the newest 100 entries of the feed from Step 0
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
   - Each agent should verify the fix with the lint and type checks, and with its regression test in the pull request's CI
   - If practical, hit the route or UI flow again and confirm the incident no longer reproduces

5. **Wait for all agents to complete**, then:
   - See that the regression test of each fix ran and passed. Where the pull request's CI does not run them, start them on a CI machine with the command `CLAUDE.md` names.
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

- The incident feed from Step 0
- The backend's error log
- Frontend runtime reports (an error boundary, `window.error`, `unhandledrejection`), where the repository has a frontend that sends them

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

You are an incident-response agent of this repository. Claim your own worktree first, as this repository's
`CLAUDE.md` says, and work only there. Never edit, branch or commit in the shared
checkout or in <repo root from Step 0>, the folder this brief was written in.

Your assigned incident cluster:
[list of incident messages, routes, counts]

For each incident:
1. Identify the root cause — not just the surface error
2. Fix the smallest surface that restores correctness
3. Add a regression test that would catch the same failure
4. Verify that the route/path can no longer produce the error
5. Run the lint and type-check commands from Step 0
6. Commit: "Fix incident: <route/kind> — <what was wrong>"

Rules:
- Fix the real bug, not just the symptom
- Do NOT mark an incident solved without regression coverage
- If the fix crosses ownership boundaries, note which files you touched outside your scope
- Do NOT change what the product is meant to do: a wrong rule is reported, not rewritten

Delivery, once, after the last commit: push the branch and open one pull request with everything in it; the pull request's CI runs the tests. A test that fails there is repaired in the same pull request.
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
