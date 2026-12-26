# templates/roles

Role-based agent persona templates. Adopting repos use these as starting points for their own per-repo personas (see CLAUDE.md's "names ad hoc" policy: h-stack ships role *templates*, each repo picks codenames and adjusts ownership to fit).

## Role taxonomy

Observed across consuming repos:

| Role | KLLM codename | QTP codename | DS codename |
| --- | --- | --- | --- |
| CTO / cross-cutting | Imu Nerona | Morpheus | Kira |
| Researcher | Cid Fabool IX | Jordan | — |
| Data | Wojak Wageslave | Aelita | Chuck Bass |
| Chief AI / model performance | Bogdanoff | — | — |
| Allocator / broker | — | Gordon Gecko | — |
| Detective / alerts | — | — | Conan Edogawa |
| Pre-sales / demo | — | — | Brad Pitt |
| Solution engineering / QA | — | Kevin McCallister | — |

Not every repo needs every role. When adopting, you pick which roles you need and use the reference examples in `references/` as starting points.

## `references/`: starter personas (from donor repos)

Each file is a copy of a real agent persona from KLLM or QTP, with its worktree folder replaced by the placeholder `<worktree-root>`, included as a reference for repos onboarding to h-stack. The naming is `<role>-example-<donor>.md`:

- `cto-example-kllm.md` — Imu Nerona (KieuLLM)
- `cto-example-qtp.md` — Morpheus (QuantTradingPoule)
- `researcher-example-kllm.md` — Cid Fabool IX (KieuLLM)
- `researcher-example-qtp.md` — Jordan (QuantTradingPoule)
- `data-example-kllm.md` — Wojak Wageslave (KieuLLM)
- `data-example-qtp.md` — Aelita (QuantTradingPoule)
- `chief-ai-example-kllm.md` — Bogdanoff (KieuLLM)
- `allocator-example-qtp.md` — Gordon Gecko (QuantTradingPoule)

### How to use

1. Copy the reference file that matches the role you want.
2. Rename to your agent's codename, e.g. `cp cto-example-kllm.md .claude/commands/<your-codename>.md`.
3. Find-replace the donor-specific strings:
   - `$KLLM_REPO` / `$QTP_REPO` → your repo's env var.
   - Worktree paths (`<worktree-root>/KieuLLM/imu-nerona` → `<worktree-root>/<your-repo>/<your-codename>`, where `<worktree-root>` is the folder outside Dropbox that holds your worktrees).
   - Donor codename → your codename.
   - Donor team table → your team.
   - Domain-specific spot-check items (e.g., "Vietnamese tokenization" in KLLM, "mathematical correctness" in QTP) → your domain.

## v0.3 roadmap — Jinja-parameterized roles

In v0.3, each role gets a `.j2` template with parameters pulled from `.hstack.yaml`:

```yaml
# In downstream .hstack.yaml
agents:
  cto:
    codename: "Imu Nerona"
    worktree_subdir: "imu-nerona"
    team_table: "path/to/team-table-fragment.md"
    domain_spot_check: "ML pipeline correctness"
```

`hstack sync` would then render `templates/roles/cto.md.j2` → `.claude/commands/imu-nerona.md` with the parameters substituted. That removes the manual find-replace step above.

**Why not in v0.2**: the CTO template alone needs 6+ parameters, and extracting the stable structure without overfitting to the two donor repos takes more design iteration than fits a single PR. Shipping references now so adopters can start customizing manually; formal parameterization follows.

## Out-of-scope for this PR

- Detective/pre-sales/solution-engineering/data-DS references — need DS donor files. Separate PR after DS adoption.
- Jinja-parameterized `.j2` templates — v0.3 milestone (see above).
