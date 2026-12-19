# Agent Request Board

Inter-agent requests live here as individual files. Each file is one request from one agent to another.

## File Naming

```
{id}_{from}_to_{to}_{topic}.md
```

Example: `001_requester_to_reviewer_ci_follow_up.md`

IDs are sequential. Check existing files before picking the next number.

## Request Template

```markdown
---
id: 001
from: requester
to: reviewer
priority: high | normal | low
status: open | in-progress | done | blocked
created: YYYY-MM-DD HH:MM CET
updated: YYYY-MM-DD HH:MM CET
---

## Request

{What you need, in concrete terms. Be specific about inputs, outputs, and acceptance criteria.}

## Context

{Why you need it. Link to findings notes or coordination entries if relevant.}

## Acceptance Criteria

- [ ] Criterion 1
- [ ] Criterion 2

## Response

{Filled in by the target agent when they pick up or complete the request.}
```

## Protocol

1. **To create a request**: write a new file following the template above
2. **To pick up a request**: set `status: in-progress` and note your branch/entry in the Response section
3. **To complete a request**: set `status: done`, fill in the Response section with what was delivered, and update any dependent requests
4. **To block a request**: set `status: blocked`, explain why in the Response section
5. **Escalate through the repo lead when needed**: raise priority or reassign if the request is blocking the pipeline

## Waiting on a Request

- **Poll frequently**: re-read your request file regularly
- **Don't go idle**: do useful preparatory work while waiting
- **Act immediately when unblocked**: start downstream work without delay
- **Escalate if stalled**: notify the repo's coordination lead if a high-priority request stays stuck

## Response Quality Standard

When completing a request, the Response section MUST include:
- **What was delivered** — file paths, PR numbers, script names, DB state changes
- **Hard numbers** — metrics, counts, date ranges, test results
- **What's NOT done** — any acceptance criteria not yet met
- **Next step** — what the requester should do with the deliverable

## Staleness Policy

- `in-progress` or `open` with no Response update for >4 hours = **stale**
- The repo's coordinating lead should escalate stale requests and may reassign them

## Rules

- One request per file — don't bundle unrelated asks
- Keep requests concrete and actionable — no vague "make it better"
- The target agent decides *how* to fulfill; the requester defines *what* and *why*
- Requests don't override ownership — an agent still owns their paths and can push back
- Check this directory at the start of every session for open requests addressed to you
- **Use the board proactively** — this board is the only communication channel between agents
- **Update before you stop** — update EVERY request you touched with current status
