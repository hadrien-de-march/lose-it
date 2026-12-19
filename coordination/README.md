# templates/coordination

Canonical coordination protocol for multi-agent work. Synced into `<consuming-repo>/coordination/` by `hstack sync` (v0.2.0+).

## What's here

| File | Provenance | Purpose |
| --- | --- | --- |
| `CURRENT_ACTIONS.md` | hstack starter | Pointer file. Live per-PR claims live as fragments under `current_actions.d/`; cross-branch overview lives in `gh pr list --state open`; inter-agent asks live in `coordination/requests/`. This file explains why and links to all three. |
| `current_actions.d/` | hstack starter | Per-PR active-claim fragment directory (one file per branch). Replaces the old shared "Active Entries" board edit point that conflicted on every back-to-back PR. See `current_actions.d/README.md` for format. |
| `CODEX_FIX.md` | hstack starter | Natural-language issue workflow: `codex:fix` labels request autonomous Codex fixes and PR ownership |
| `TEAM_PROTOCOL.md` | hstack starter | Generic coordination protocol covering identity, ownership, request flow, and staleness |
| `requests/README.md` | hstack starter | Format + workflow for inter-agent request files (`NNN_{from}_to_{to}_{topic}.md`) |

## Intended Usage

- These files are starter templates, not a complete operating system for every repo.
- Consuming repos should customize the team roster, escalation owner, and any domain-specific delivery rules after syncing.
- The defaults focus on coordination mechanics that are broadly reusable across repos and runtimes.

## Adoption steps (v0.2 manual)

1. `hstack sync` copies these files into `<consuming-repo>/coordination/`.
2. In each downstream repo, add coordination-board rules to your CLAUDE.md if not already there:
   ```markdown
   ## Multi-Agent Coordination

   Drop your per-branch active-claim fragment in `coordination/current_actions.d/<branch-slug>.md` (kebab-case slug; one file per branch; no shared edit point). Inspect other agents' claims with `python3 scripts/coordination_fragments.py --list-remote`.
   Use `gh pr list --state open --json number,title,headRefName,body` for the cross-branch overview (the `--json` form is required — default `gh pr list` does not print the body, which is where each PR's scope lives).
   Use `coordination/CODEX_FIX.md` for the GitHub issue -> `codex:fix` -> Codex PR workflow.
   File inter-agent requests in `coordination/requests/` — see README.
   See `coordination/CURRENT_ACTIONS.md` for the rationale on why active claims are per-branch fragments rather than a shared file.
   ```
3. Customize the starter text for the consuming repo:
   - add the repo's actual agent roster or role map
   - document the repo's escalation owner if one exists
   - add any domain-specific workflow constraints that belong in coordination docs

## Known limitations (v0.2)

- These are generic starter documents, so most repos will still want to tailor names, examples, and escalation paths after sync.
