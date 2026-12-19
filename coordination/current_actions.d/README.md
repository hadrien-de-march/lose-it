# Current Actions Fragments

Drop one markdown file here per active PR branch:

```text
coordination/current_actions.d/<branch-slug>.md
```

`<branch-slug>` is the PR branch name converted to a filesystem-safe
kebab-case slug (replace `/` with `-`). One file per branch means no
shared edit point and therefore no merge conflicts between unrelated
PRs.

## Recommended fragment shape

The body is free-form markdown. A short bullet list works well:

```markdown
- branch: `feat/some-thing`
- status: in_progress
- started_at: 2026-04-27T11:30:00Z
- scope: replace shared CURRENT_ACTIONS.md board with per-PR fragments
- owned_paths:
  - `coordination/CURRENT_ACTIONS.md`
  - `scripts/coordination_fragments.py`
- notes: waiting on CI
```

The validator (`python3 scripts/coordination_fragments.py --check`)
only enforces two things:

1. filename matches `<slug>.md`
2. body is non-empty

Everything else is convention so teams can adapt the fragment body to
their repo.

## Workflow

1. Before substantive edits, inspect existing claims:
   - `python3 scripts/coordination_fragments.py --list` for fragments
     in your local checkout (your branch + main).
   - `python3 scripts/coordination_fragments.py --list-remote` for the
     cross-branch view: enumerates every open PR via `gh pr list` and
     fetches each branch's fragments via `gh api repos/.../contents/...`.
     This is the only way to see concurrent open-PR claims, since
     fragments live only on each PR's own branch until merge.
2. Add your own fragment here.
3. Update it as scope or status changes.
4. Delete it before merge so `main` does not accumulate stale claims.
