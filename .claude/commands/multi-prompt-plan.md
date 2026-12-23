---
description: "Split a large implementation into numbered prompts with a dependency-aware plan artifact and runtime-native model-tier/effort recommendations for Claude, Codex or Grok executors. Use when the user says 'plan this in prompts', 'multi-prompt', 'mpp', or when a task is too large for a single pass."
aliases: ["mpp"]
---

# Multi-Prompt Implementation Plan

You are designing a multi-prompt implementation plan for a large feature. Follow this process.

## Step 0 — Declare the Execution Runtimes

Before assigning any model, declare the plan's execution scope: `Claude`, `Codex`, `Grok`, or a portable combination (`Claude or Codex`, `Grok or Codex`, `Claude, Codex, or Grok`).

Resolution order:

1. If the user says the plan may be executed by more than one runtime, select the matching portable scope and keep independent recommendation columns per runtime.
2. Otherwise, the user's explicit executor choice wins.
3. Otherwise, an executor named in the request or the parent plan wins.
4. Otherwise, use the runtime authoring the plan and state that assumption.

Never put one runtime's model names in a plan scoped to another. A portable plan publishes an explicit tier/effort pair per runtime per prompt and one dispatch instruction per runtime; the model families do not share one capability ladder. If a single-runtime plan changes runtime later, regenerate the model/effort table before dispatch.

## Step 1 — Research

Use the runtime's read-only exploration capability (a read-only exploration subagent where one exists) to understand the existing codebase:

- What modules already exist that can be reused?
- What patterns does the codebase follow?
- What are the dependencies between components?
- Does an OPERATOR RULING, a `DECIDED:` comment, or a `CLAUDE.md` / `docs/` rule already settle a design question the plan would otherwise ask? Follow it; do not re-open it inside a prompt.

## Step 2 — Design the DAG

Identify the dependency graph between implementation steps:

- Which pieces are pure computation (no database, no I/O, no async)?
- Which pieces need schema changes or migrations?
- Which pieces are service orchestration?
- Which pieces are external interfaces (API, CLI, workflow)?
- Which pieces are UI?

## Step 3 — Split into prompts

Each prompt should be:

- **Self-contained**: completable in one session.
- **Testable**: ships its own tests that pass independently.
- **Ordered by dependency**: earlier prompts never depend on later ones.
- **~200-500 lines of new code** (not counting tests), and within the repo's code-size limits (`docs/engineering-standards.md`) — a donor file that exceeds them is SPLIT on the way in, and the prompt says how.

Structure each prompt as:

```
### Prompt N/M — Title
- **Agent**: <one persona from the list below>
- **Execution runtimes**: Claude / Codex / Grok / portable combination — must match the plan-level scope
- **Model + effort**: the runtime-native model TIER and a supported effort; for a portable plan, separate `Claude tier / effort`, `Codex tier / effort` and `Grok model` fields as applicable
- **Fallback tier / effort** (optional, per runtime): an explicit same-runtime downgrade
- New files to create
- Files to modify
- Key functions/classes
- Tests to write
- Acceptance criteria (what must pass)
```

### Agent selection

Pick the persona whose role owns the prompt's domain. This repo declares these in `.hstack.yaml` under `agents:` (role → persona):

- **atwater** — `cto`
- **lavoisier** — `researcher`
- **keys** — `solution_engineer`

Assign independent prompts to different personas so they can run concurrently. A prompt that fits no declared role goes to the persona of the closest role, and the plan says so.


## Step 4 — Model & effort recommendations (per prompt)

Every prompt carries a runtime-native MODEL TIER and EFFORT so the dispatcher sets both explicitly. **Record tiers, not pinned model IDs**: model catalogs move faster than plans, so the plan names the rung and the dispatcher resolves it against the runtime's live catalog at dispatch time, then writes the resolved ID into the dispatch log.

Recommend the **least capable tier that can execute the prompt correctly**; the recommended effort is stated for that tier:

| Work class | Tier |
|---|---|
| Mechanical / narrow — docs-only edits, narrow tests, simple refactors, PR mechanics | cheapest |
| Balanced implementation — ordinary features, API/UI work, bounded debugging | balanced |
| Difficult / high-blast — architecture, migrations, concurrency, exactness invariants, guard design | strongest |
| Extreme safety-critical, where the strongest tier at its highest ordinary effort is not enough | top (the strongest tier at its maximum effort, or the runtime's top rung) |

- **Claude**: tiers are the model families the Agent tool exposes, cheapest to strongest — `haiku < sonnet < opus < fable` where the runtime offers the top rung. Effort order is `low < medium < high < xhigh`.
- **Codex**: tiers are the current family's rungs in the runtime-exposed catalog (small < mid < frontier). Effort order is `low < medium < high < xhigh < max < ultra`, subject to the selected model's supported values; keep `max`/`ultra` for the extreme safety-critical class. Read the live catalog; never invent an ID. If the catalog cannot be read, say so and date the decision.
- **Grok**: record the model id `grok models` lists at authoring time and pin it with `-m <id>`. Do not invent a tier ladder for Grok, and do not translate another runtime's pair into a Grok id.

In a portable plan, the cross-runtime table above is an authoring guide for constructing each runtime's pair, not a claim of equivalence and never a dispatch-time translation. Mark a pair `dispatch verification required` when the authoring runtime cannot verify the other runtime's catalog live.

### Execution resolution

1. Dispatch the recommended same-runtime tier and effort when supported.
2. A downgrade is legal only when the prompt has an explicit same-runtime override (its fallback field). Otherwise stand down and request a capable executor.
3. Never compare or `min()` a Codex model against a Claude tier, or either against a Grok model.
4. Preserve an explicitly user-pinned model; say so if it is below the prompt's safe floor instead of silently substituting another.
5. State the resolved runtime/model/effort at the top of the execution log.

## Step 5 — Dependency DAG and parallelism

Draw an explicit dependency DAG. **Maximize parallelism**: prompts that do not depend on each other go to different agents and run concurrently.

```
Prompt 1 (<agent A>) ──┐
                       ├──→ Prompt 3 (<agent A>)
Prompt 2 (<agent B>) ──┘         │
                                  ├──→ Prompt 5 (<agent C>)
Prompt 4 (<agent B>) ────────────┘
```

And as a table:

| Prompt | Depends on | Agent | Runtime scope | Claude tier/effort | Codex tier/effort | Can run in parallel with |
|---|---|---|---|---|---|---|
| 1 | — | <agent A> | Claude or Codex | strongest / high | frontier / high | 2, 4 |

When presenting to the user, say explicitly: "Prompts X and Y can run in parallel on different agents."

## Step 6 — Write the plan artifact

Save the plan to `coordination/implementation_plans/YYYY-MM-DD_<topic>.md` (the directory is the `implementation_plans_dir` knob in `.hstack.yaml`) with:

- Executive summary (what and why)
- Architecture decisions (with rationale)
- Dependency DAG (ASCII + table)
- Numbered prompts with full detail
- File inventory table
- Risk/challenge notes

The artifact is Markdown and is exempt from the code-size caps: keep it in ONE file so it can be pasted into a fresh session; never split it "for the 400-line cap".

## Step 7 — Present to the user

Show the prompt list as a numbered summary with the dependency DAG. Highlight which prompts can run in parallel. Ask which prompt(s) to start with.

## Wave dispatch

When executing, dispatch a WAVE — every prompt whose dependencies have all merged — as parallel subagents, each with runtime, tier and effort set to the resolved values:

- **Claude dispatch**: set the Agent tool's model tier. If the tool exposes no per-agent effort knob, put the resolved effort in the prompt header and the dispatch log so it stays an explicit thoroughness requirement.
- **Codex dispatch**: set both `model` and `reasoning_effort`. An override needs a fresh (non-forked) agent context — a full-history fork inherits the parent's model — so inline every dependency the agent needs.
- **Grok dispatch**: set `-m <id>` to the recorded model id.
- **Inline the prompt text**: agents run from `main` or fresh worktrees that may not contain the (possibly unmerged) plan file — paste each prompt's full text into the agent prompt rather than referencing the plan by path.
- **Tell every wave agent how to wait** (the agent rules' "A subagent waits in the foreground" bullet; carry it in every wave brief). Where the SubagentStop hook is registered and `$HSTACK_SUBAGENT_STOP_WAIT` is not `off`, it starts one background command that exits on its event or its deadline and ends its turn: the hook wakes it. Everywhere else, and after the 12th wake-up, nothing wakes it and the stream watchdog kills it after 600 s, so it must wait in the FOREGROUND and never end its turn while a command it started still runs. It never waits on Monitor. In the foreground form it starts a long command (a CI run, a review) with `run_in_background` writing to a log, then polls that log in foreground Bash calls of at most 150 s each, until an end or a failure marker appears, its PR merges or it is genuinely blocked, and reports back only then.
- **Serialize a shared destructible resource.** Two concurrent test sessions that share one template database, fixed port or scratch tree destroy each other's state. At most ONE prompt per wave holds such a lane; every other prompt's acceptance must be satisfiable without it, and the dispatch log names the holder.
- **Respect the in-flight ceiling.** A shared CI runner pool is the binding constraint, not authoring: cap the number of plan PRs in flight at once (and say what the cap is in the dispatch log) rather than opening every independent prompt at the same moment.
- **Stand-down checks run first**: prompts landing deferred-finding fixes, or anything a daemon may also pick up, begin with the duplicate/claim check and stop cleanly if the work is already owned.
- **Right-size review-fix rounds.** When an agent-review round comes back on a prompt's PR, do NOT resume the prompt's heavyweight implementation agent by default. Triage the finding batch by its HARDEST item and spawn a FRESH agent at the least capable tier that can execute the fixes correctly: mechanical findings (module/function splits, exit codes, lint-shaped MEDIUMs, PR-body edits) → cheapest tier at low/medium effort; ordinary code fixes with tests → balanced tier at medium/high; subtle findings (concurrency or cancellation semantics, exactness invariants, guard design) → strongest tier at the prompt's safe effort floor. Hand the fix agent the verbatim findings (including the reviewer's fix proposal), the PR number and exact head SHA, the branch, and the one-batched-push + writer-lease + body-resync rules. Resuming the original implementer is the exception — deep in-flight context a fresh agent cannot cheaply reload — not the default.
- **Time-gated prompts** (waiting on an external event: a release, a posting window) are NOT dispatched with the wave; record their trigger and revisit.

## Context isolation between prompts

Each prompt is executed in a **fresh conversation**. To make sure the agent can pick up where the last prompt left off:

- **Each prompt's text is fully self-contained** — every file path, function signature and design decision inline. Never "as discussed above" or "continuing from prompt N": the agent has NO memory of prior prompts.
- **Start each prompt with**: "You are <agent>. Read CLAUDE.md, then read <specific files created by prior prompts>. Your task is…"
- **List prior-prompt outputs explicitly**: "Prompt 1 created `<path>` with class `<Name>`. Read it before proceeding."
- **End each prompt with a verification gate**: the repo's local quality gate — the lint, type-check and test commands `CLAUDE.md` names — and "all must pass before you push".
- **Save the full prompt text** in the plan artifact so the user can copy-paste it directly into a fresh session.

## Rules

- Always check what already exists before designing new modules; prefer extending existing patterns over inventing new ones.
- Pure computation modules come first, service layers second, interfaces and UI last.
- Every prompt includes tests.
- Each prompt produces exactly one PR; later prompts, and fixes to conflicts between them, never revert or overwrite the intended changes of an earlier in-flight prompt's PR.
- Each prompt is self-contained for its assigned agent and executable by every runtime the plan declares, without context from prior conversations.
- Continue prompt by prompt (or wave by wave) until the plan completes or a prompt fails; a failure is reported with its exact blocker, never silently skipped.
