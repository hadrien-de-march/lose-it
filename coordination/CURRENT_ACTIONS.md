# Current Actions

Active multi-agent work lives in three authoritative places — none
is this file:

- **Per-PR active-claim fragments.** Each agent owning a PR drops
  one fragment file in
  [`coordination/current_actions.d/`](current_actions.d/) naming
  what they are doing right now. One file per branch → no shared
  edit point → no merge conflicts. See
  [`current_actions.d/README.md`](current_actions.d/README.md) for
  the format.
- **Open pull requests.** `gh pr list --state open --json
  number,title,headRefName,body` enumerates every branch + PR
  currently in flight; the branch name, PR title, and PR body
  together describe what each agent is doing. The fragment files
  are the per-branch detail; the PR list is the cross-branch
  overview.
- **Inter-agent requests.** [`coordination/requests/`](requests/)
  is the system of record when one agent needs work from another
  (see the README there for format and workflow).

This file used to be a shared in-file claims board maintained by
direct edits from every agent. Concurrent edits to a single shared
block conflicted on every back-to-back PR — a real, repeated cost.
The first iteration removed the in-file board entirely (hstack#261),
relying only on `gh pr list`; the second iteration (this file)
brought back per-PR active-claim detail via fragments under
`current_actions.d/`, the same design pattern that killed the
`CHANGELOG.md` conflict in hstack#238. Each agent gets its own
fragment file → no conflicts → cross-agent visibility preserved.

## Before you start editing code

1. `python3 scripts/coordination_fragments.py --list-remote` to see
   every other agent's active claim across ALL open PRs (this fetches
   each open PR's branch via `gh api` so concurrent claims that have
   not yet merged are visible — a strict improvement over the old
   shared-board scheme, which only revealed claims after merge).
   `--list` (no -remote) is the local-only variant (your branch +
   main); use it when you cannot reach GitHub or do not need the
   cross-branch view.
2. `gh pr list --state open --json number,title,headRefName,body`
   to see every open PR (the cross-branch PR overview — each PR's
   body summarizes its scope; complementary to the per-branch
   fragments).
3. Skim [`coordination/requests/`](requests/) for any request
   addressed to your role.
4. Open your branch from a worktree (never from the shared primary
   checkout — see your repo's `.claude/commands/own-pr.md` and the
   Dropbox-Safety Rule in `CLAUDE.md`).
5. Drop your own claim fragment at
   `coordination/current_actions.d/<branch-slug>.md` (kebab-case
   slug derived from your branch name).
