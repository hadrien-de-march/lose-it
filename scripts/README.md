# templates/scripts

Canonical shell helpers synced into `<consuming-repo>/scripts/` by `hstack sync`.

## Included Scripts

The repo-root `templates/` tree is the canonical source used when hstack is run from a source checkout. It intentionally includes the same script set as the packaged `src/hstack/resources/templates/` tree.

Current scripts:

- `activate-safety-hooks.sh.j2`
- `agent-review-prompt.md`
- `agent-review.sh`
- `codex-fix-issue.sh` (run by hand, no workflow or label starts it; manual `codex:fix` feature: turns a human-labelled `codex:fix` issue into an initial PR, then hands it to the own-PR daemon — unrelated to medium-defer, which is codex-free)
- `codex-own-pr-batch.sh` (7-line wrapper → `codex_own_pr` Python package)
- `codex-own-pr-daemon.sh` (7-line wrapper → `codex_own_pr` Python package)
- `codex-own-pr.sh` (7-line wrapper → `codex_own_pr` Python package)
- `codex_own_pr/` (Python package: `cli.py`, `child.py`, `daemon.py`, `state.py`, `snapshots.py`)
- `legacy/` (original bash versions preserved as `.bak` — referenced by the Python `run` and `batch` subcommands)
- `fetch-recent-screenshots.sh`
- `guarded-gh-pr-merge.sh`
- `install-pr-daemon-launchd.sh`
- `pr-daemon-runner.sh`
- `pr-daemon.sh`
- `revert-bad-pr-merge.sh` (operator-invoked only — refuses without `--operator-requested`; no auto-reverts of merged work, operator directive 2026-07-14)
- `run-local-quality-gate.sh`
- `worktree-claim.sh`
- `zip-project.sh`

## Notes

- Some scripts are generic already; others still contain donor-era assumptions that are being removed incrementally as the template surface is hardened.
- `activate-safety-hooks.sh.j2` is parameterized because it needs the consuming repo's env-var prefix.
- `hstack sync` should keep the repo-root and packaged template trees in lockstep. If you add or remove a script, update both copies in the same change.
