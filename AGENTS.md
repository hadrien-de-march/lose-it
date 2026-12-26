# AGENTS.md

- Bump `version.txt` (semver) in every PR that changes `src/` or `pyproject.toml` — CI tags `v{version}` on merge and fails if either differs from an existing tag of that version.
- Project is in alpha: stay on `0.x.x` (no `1.0.0` yet); bump patch for fixes, minor for behavior changes.

<!-- >>> hstack managed block (do not edit; hstack sync rewrites it) >>> -->
## hstack runtime entrypoint (managed block)

Rendered by `hstack sync` from hstack's `templates/agent-rules/AGENTS.md.j2`; change it upstream in hstack, never here.

- **One shared policy.** The hstack managed block in `CLAUDE.md` is the canonical rule set for every runtime, Codex included. Read it completely before acting and follow it as written; it is not Claude-only guidance. Where a section opens with **Read**, open the page it names at the moment that line gives: the page binds the same.
- **One set of playbooks.** Procedures live in `.claude/commands/*.md`. When `CLAUDE.md`'s "Triggered procedures" table matches the request, load that file and follow it. Do not fork a second procedure.
- **Interactive questions.** Where the shared policy says `AskUserQuestion`, use your runtime's interactive-question tool. Without one, end your turn with an explicit question listing concrete options and their costs; a paragraph reporting "blocked" is not a question.
- **Goal priorities weight value.** In the "backlog" and "velocity" triggers, when a goal lists sub-goals with "(Prio N)" numbers (higher = more urgent), an item's value counts at value x (its sub-goal's Prio / the goal's highest Prio); an item serving several sub-goals sums its parts; rank, Value/cost, Value/AI% and velocity use the WEIGHTED value, and backlog tables show the weight; a goal without Prio numbers weights everything x1.0.
- **Precedence.** System and runtime instructions, then direct user instructions, then this repo's own `AGENTS.md` content, then `CLAUDE.md`, then the matching playbook.

### Model and effort (every delegated run)
- **Model and effort:** for every subagent, choose the model and effort that maximise value delivered per unit of AI budget, not the cheapest or the strongest by default (OPERATOR ORDER 2026-11-24, for every hstack repository and for the Codex instructions too).
  - Price a launch by the whole task: a cheaper model that needs extra review rounds, a re-run or a rescue costs more than a stronger one that finishes right the first time. The task class sets the ceiling (`CLAUDE.md` "Subagent launches"): the strongest model and high effort for code on the repository's critical path, operator-ruling changes and anything reviewed before merge; a mid model at medium effort for read-only investigation and measurement; the cheapest model at low effort for mechanical work (polling, PR mechanics, data staging).
  - Always set model AND effort explicitly; never inherit the session's.
  - Gate on the burn averaged over max(3 h, expected run / cap): over budget, lower the effort of new launches first, then the model, and hold only if that is not enough. Say which.
  - Each model has its own weekly limit: before a long launch, check that its pool has room, and make every agent resumable (progress file in its scratch folder, local commits as it goes) so a limit hit costs minutes, not the work.
  - Announce each launch in one line: task, model, effort, why, and the measured burn (1 h and 3 h).
- **For Codex**, "subagent" means any delegated Codex run (a sub-agent, `codex exec`, a spawned worker), and "strongest model" means the strongest Codex model your account offers, at high reasoning effort; "mid" and "cheapest" are the mid and smallest Codex models. The Opus and Fable defaults in `CLAUDE.md` are Claude's own.

### Token budget (Codex/GPT)
- **Measure your burn, never estimate compliance.** At every check-in and before spawning an agent, run `python3 scripts/codex_usage_burn.py budget --session <your session id> --budget <your goal's target, default 0.35>`; a unique prefix is enough. Read every configured machine and runner. Include recorded child agents; missing sources or calibration mean INCOMPLETE / UNKNOWN, never UNDER.
- **Per session, never summed across accounts.** The cap is % of the account's WEEKLY limit per hour per session. One-off grants are fixed percentage points on top, never a higher hourly cap; state when spending one.
- **"budget" trigger.** When the user says "budget", answer with ONE table: session plus recorded children and the average per active interactive root session with N stated, over the last 1 h and 3 h, each OVER/UNDER against the goal's cap. CI reviews stay separate: report percentage points per logical review with N reviews, including recorded children and retries; never divide by interactive sessions or apply the session cap to a review. Label fitted percentages as estimates separately from measured tokens. Missing calibration stays UNCALIBRATED / UNKNOWN; never convert Claude's weights or raw tokens by hand. Add the account's weekly % used and reset in Europe/Paris from its own Codex usage page (`https://chatgpt.com/codex/settings/usage`), or explicitly dated direct server snapshots from its rollouts when the page is unavailable.
- **Budget cooldown preserves an active goal.** A recoverable time-only budget cooldown is a wait, not completion, abandonment, or a reason to mark the goal blocked. Save a checkpoint, keep a real bounded waiter/timer and its process handle, then resume the same goal after fresh admission evidence. Honor an explicit user stop and runtime limits. A receipt file alone is not a live waiter. Do not finish a turn just to provoke immediate continuation or poll through repeated model turns: that consumes the budget being cooled down.
- **Explicitly authorized operating estimates.** If the operator authorizes estimated pacing while the meter is UNKNOWN, use `python3 scripts/codex_budget_wait.py --policy <policy.json> --state-file <receipt.json>`. Declare the account, local roots, recorded session family, model/class coefficients and their provenance, hourly cap, working limit, and next-batch-plus-checkpoint reserve. This is an operating estimate, never measured compliance; the meter remains UNKNOWN. Reload coefficients at checkpoints using observed usage, and reserve the cost of measurement itself. The local process checks counters without model/API calls. Keep its handle and use an interruptible runtime wait where supported; after it exits, check fresh evidence before a bounded work batch. Respect runtime waiting limits, terminal timeout/errors and user input; do not invent activity, silently restart a failed waiter, launch models to keep busy, or claim guaranteed wake after the runtime/session terminates.
- **When OVER.** No subagents, or one small-model low-effort agent with a hard ceiling; use bounded shell waiters, GitHub polls at least 5 minutes apart, short batched turns and narrow tests. Do not reread large files/logs.

| Codex skill | Wraps the shared playbook |
|---|---|
| [`.codex/skills/accelerate-ci/SKILL.md`](.codex/skills/accelerate-ci/SKILL.md) | [`.claude/commands/accelerate-ci.md`](.claude/commands/accelerate-ci.md) |
| [`.codex/skills/fix-gh-issues/SKILL.md`](.codex/skills/fix-gh-issues/SKILL.md) | [`.claude/commands/fix-gh-issues.md`](.claude/commands/fix-gh-issues.md) |
| [`.codex/skills/focus-review/SKILL.md`](.codex/skills/focus-review/SKILL.md) | [`.claude/commands/focus-review.md`](.claude/commands/focus-review.md) |
<!-- <<< hstack managed block <<< -->
