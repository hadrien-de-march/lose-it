# Team Protocol

Read this fully before starting work in a coordinated multi-agent repo.

## Identity

- Your role, mandate, and workflow should be defined in the repo's agent command files, typically under `.claude/commands/`.
- Read the command or skill file that matches your assigned role before editing code.
- If the repo keeps a separate ownership map such as `AGENTS.md`, treat it as canonical for path ownership.

## Before You Start

1. Read the repo-wide instructions (`CLAUDE.md`, `AGENTS.md`, and any role-specific command file).
2. Check open requests in `coordination/requests/`.
3. Inspect the live coordination signal in two complementary places:
   - `python3 scripts/coordination_fragments.py --list-remote` — every agent's per-branch active-claim fragment. One file per branch, no shared edit point. Drop YOUR fragment at `coordination/current_actions.d/<branch-slug>.md` before editing code.
   - `gh pr list --state open --json number,title,headRefName,body` — every open PR's branch + title + body. The `--json` form is required because default `gh pr list` does NOT include the body, which is where each PR's scope lives.
   See `coordination/CURRENT_ACTIONS.md` for why active claims are per-branch fragments rather than a shared file (same conflict-elimination pattern that killed shared `## [Unreleased]` edits via `changelog.d/`).
4. If your scope overlaps an in-flight PR (whether visible via fragment or open-PR list), coordinate via `coordination/requests/` rather than opening a duplicate.

## Ownership

- Respect the repo's ownership map when one exists.
- If you need to touch another agent's path, coordinate first through `coordination/requests/`.
- Keep your PR description scope narrow; update the description (title and body) when scope changes so the open-PR list stays an accurate picture of in-flight work.

## During Your Session

- Re-read `coordination/requests/` periodically so you do not miss new requests or unblock events.
- Update any request you touch with concrete status changes, not vague notes.
- If another agent is waiting on your work, post the deliverable promptly with exact file paths, branches, and blockers.

## Request Board

`coordination/requests/` is the system of record for inter-agent communication.

Use it when:

- you need work from another agent
- you are handing off work or findings
- you are blocked
- you are escalating a stale dependency

Do not rely on side channels when the request board should carry the state.

## End Of Session

Before you stop:

1. Update every request you touched to `done`, `in-progress`, or `blocked`.
2. Add a concrete Response section describing what changed, what remains, and what the next agent should do.
3. Update your PR description to reflect the current scope (or close the PR if abandoned). The open-PR list IS the active-work board; an out-of-date description silently misleads other agents.

## Staleness

- A request that stays `open` or `in-progress` without a meaningful update for several hours is stale.
- Escalate stale blockers through the request board and notify the repo's coordinating lead if one is defined.

## Shared Rules

- Code and comments stay in English unless the repo explicitly says otherwise.
- Follow the repo's published lint, type-check, test, and merge-gate rules.
- Use feature branches and PRs unless the repo documents a different workflow.
- Keep Claude and Codex instructions aligned when the repo uses both runtimes.

## Customization

This starter protocol is intentionally generic. Consuming repos should customize it with:

- their actual agent roster
- any repo-specific ownership map
- escalation ownership
- domain-specific delivery rules
