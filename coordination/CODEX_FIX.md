# Codex Fix Requests

Use GitHub issues as the natural-language entry point for repo fixes.

## Trigger

Add the `codex:fix` label to an issue to request autonomous Codex repair work.

The normal human-facing instruction can stay plain language:

```text
File an issue on <repo/problem> and ask it to be fixed.
```

The automation contract is:

1. A GitHub issue describes the problem, expected behavior, and any useful reproduction notes.
2. A maintainer or trusted helper applies `codex:fix`.
3. The `Codex Fix` workflow runs `scripts/codex-fix-issue.sh`.
4. The script investigates with Codex, changes the repo, runs the local quality gate, commits, pushes, and opens a linked PR ready for review. Draft PRs are forbidden for `codex:fix`: open a ready-for-review PR or open no PR/close the PR if it should not proceed, because `Agent PR Review` skips drafts.
5. The own-PR daemon takes over the PR, addresses CI/review feedback, and keeps working until the PR is merged or blocked.

## Issue Content

Good issue text is enough; it does not need special syntax. Include:

- what is broken or missing
- how to reproduce or observe it
- what "fixed" should mean
- relevant files, screenshots, logs, or command output when available

Do not put secrets, tokens, private credentials, or one-off local paths in the issue body.

## Labels

- `codex:fix` starts the fix workflow.
- Remove `codex:fix` or add a blocking comment if the issue should pause before a PR is opened.
- Use repo-specific priority, area, or owner labels as usual; they are context for the agent, not triggers by themselves.

## Expected Result

The agent should open a ready-for-review PR that references the issue, usually with `Fixes #<issue-number>` in the body. It must not leave a draft PR behind. If the issue requires upstream hstack changes, the fix may first land in hstack, then propagate back into this repo through a version bump and `hstack sync`.

If the agent cannot complete the work safely, it should comment on the issue or PR with the blocker and leave the issue open.

## Bulk Issue Command

For a maintainer-directed sweep across open issues, use the `fix-gh-issues` workflow:

- Claude: `.claude/commands/fix-gh-issues.md`
- Codex: `.codex/skills/fix-gh-issues/SKILL.md`

That workflow opens issue-fix PRs, starts the own-PR daemon on each PR, and propagates merged HStack changes to reachable consumer repos.
