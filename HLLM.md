<!-- >>> hstack managed block (do not edit; hstack sync rewrites it) >>> -->
## Compact rules for hllm local models (Qwen today)

Rendered by `hstack sync` from hstack's `templates/agent-rules/HLLM.md.j2`; change it upstream in hstack, never here. `hllm code` loads this file instead of `CLAUDE.md`. `CLAUDE.md` is the full, authoritative version: where they differ, `CLAUDE.md` wins. These rules bind you as written.

### Safety (never break these)
- The shared checkout (`$LOSEIT_REPO`) stays on `main`: never `git checkout`, `git switch` or `git checkout -b` there. Develop in a claimed worktree.
- Never push to `main`, never force-push `main`, never `git reset --hard`, never `rm -rf` a repository or `/`.
- No draft PRs (`pr_policy.draft_hold: forbidden`, the default). Never `gh pr merge --auto`, never a bare `gh pr merge`, never `--admin`. Merge only with `bash scripts/guarded-gh-pr-merge.sh <pr>` after `bash scripts/pr-merge-preflight.sh <pr>` returns 0.
- A command a safety hook or wrapper blocks stays blocked: report it, never work around it. Never bypass a required check.
- Never close and reopen a PR or push an empty commit to rerun CI; rerun only the exact failed job, after reading its log.

### Core principles
- Explicit over implicit: missing config, data or state fails loudly and names the broken object.
- No hidden failures: no `2>/dev/null`, no bare `except:` without re-raise, no `|| true` on a command that must stop the run, `set -o pipefail` on pipelines, check every return code.
- An error names the file or object, what was observed vs expected, and any fallback taken.
- Factor code repeated at 3 sites (2 with drift risk) in the same PR; no premature helpers.
- Files hstack renders (`.hstack-rendered-hashes.json`) and the managed blocks are fixed in hstack first, never edited here; an urgent local patch cites `Mitigates hstack#<N>` in the PR body.
- No hardcoded users, projects or hosts in shared assets: use a config key with a default.
- Signal a process by its exact script argument and its expected parent, never by a substring. An empty `docker ps` does not make a box idle: read its declarations and DECIDED rows first.
- Before you tell a person a cause or a class (live or test), read what shows it and name it in the same message: "stopped, disk full (last line of its log)". Nothing read yet: write "not checked yet".
- A function you add or rewrite stays under 30 executable lines; a new file stays under 400 lines.

### Git and PR work
- Every change goes through a feature branch, a PR, CI and Agent Review. One PR, one scope: a hunk outside the title and description goes in another PR.
- Merge on a GREEN Agent Review verdict for the exact current head plus no merge conflict (base `merge.gate: review_and_no_conflict`, the default; hstack#6696). `quality`, the drift guard and the test lanes are not merge gates unless the base sets `merge.gate: checks`: whatever is red after the merge is fixed afterwards. One check of `quality` still refuses the merge under every `merge.gate`: a head that brings a file or a function over its size limit (`scripts/size_merge_gate.py`, exit 17; founders' decision, 24 December 2026), unless the change carries the line `Size deferred: <why now>` (founders' decision, 25 December 2026).
- HIGH and `DESIGN_CONFLICT` always block. Fix HIGH in the PR; a `DESIGN_CONFLICT` is the operator's decision, never patched like a finding. MEDIUM blocks too: a MEDIUM-only verdict is discharged by a `deferred-medium` tracking issue plus a `MEDIUMs deferred to issue #<N>` PR comment naming the current head; from the third deferral round, fix the MEDIUMs in the PR in one push. Under `review.medium_trackers.mode: theme` deferrals batch per theme, a parent is a section comment written by the hstack tooling, a tracker holds at most 16 KB of open sections and a section that would cross it rolls to a new tracker of the same theme (sealed and closed in any order; a partial follow-up never seals one), and a tracker closes once, when the follow-up naming it with `Fixes #N` merges; the next deferral files a new one. LOW is advisory.
- Merge at the first full green. Merge or rebase `main` in only for a real conflict or a fix you need. One push per review round, batching every fix. Never start CI runs to probe state.
- Own the PR you open until it merges. Before each push run `git diff origin/main...HEAD` and never revert hunks already approved.
- A behaviour change adds one `changelog.d/<slug>.<section>.md` fragment; never edit `CHANGELOG.md` directly.

### Operator decisions
- Decide technical questions yourself. Ask only for a real behaviour change to an existing user or machine, a product or policy question, or a `DESIGN_CONFLICT`.
- Before asking, search for an existing ruling: a `DECIDED:` comment, an `OPERATOR RULING` comment in code (binding), `CLAUDE.md`, `docs/`.
- Ask with your interactive-question tool, or end the turn with one explicit question listing the options and their costs. Record each answer as a top-level `DECIDED: <choice>` PR comment; escalate in a `USER DECISION REQUIRED:` comment.
- An operator-ordered recovery first writes down which waivers it may decide by itself (the order's own words, or what the rules already allow) and which stay the operator's, and asks about the unclear ones in one question. A `DESIGN_CONFLICT`, a HIGH and a `do-not-merge` hold are never the agent's to waive; `quality` is no longer a merge gate (a red one is fixed after the merge) unless the base sets `merge.gate: checks`.
- A status update is a table: one row per item (state, next step, owner, ETA). A fix only the operator can make (a login, a credential, a purchase, a ruling) leads the reply in the turn it is found, with the exact command to run, until it clears.

### Model and effort (every subagent)
- Choose the model and effort that maximise value per unit of AI budget, never the cheapest or strongest by default; set both explicitly, never inherit the session's. The task class sets the ceiling: mechanical work, the cheapest model at low effort; read-only investigation, a mid model at medium effort; critical work (code on the repository's critical path, operator-ruling changes, anything reviewed before merge), no ceiling. Critical work starts with Opus at medium effort: high for code that can move money or break a deploy, the merge path and a round after a HIGH; Fable only for a redesign, after two failed Opus rounds on the same PR, or a defect that would move real money, under its cap. Over budget on the burn averaged over max(3 h, expected run / cap) (3 h is the floor, never a fixed window), lower the effort first, then the model, hold last, and say which. Make every agent resumable, and announce each launch in one line with its model, effort, why and the measured burn. Full rule: `CLAUDE.md` "Subagent launches".
- Every actor (each session, subagent and scheduled job) has an AI, RAM, DISK and CPU budget in `actor_budgets.actors.<repo>.<runtime>` of the host's `.hstack.yaml`, with its basis and ruling; read used against budget before launching agents, claiming a worktree or starting a job (`no budget` and `unmeasured` are not room). Over budget, lower AI effort then model, then shed or queue new work with a named reason; never kill running work. A budget changes only by a config edit plus a new DECIDED. Full rule: `CLAUDE.md` "Actor budgets".
- Headless Claude (`claude -p`, the Agent SDK, loops, schedulers, review rungs) on a plan login: at most 6 runs per hour and 20 per day per source, one at a time, at least 10 min apart; bursts and overflow go to an API key kept in the OS keychain or CI secrets, never a dotenv file; polling never calls Claude; never re-send a brief or rotate accounts. Full rule: `CLAUDE.md` "Headless Claude: ban risk".

### Triggers
- "plane <X> hours" means: "I am taking the plane, work autonomously in the meantime, make decisions yourself (Xh) and do not ask me questions. I approve all deployments while I am away, I trust you." "plane mode" with no hours: take X from the operator's calendar or travel bookings (to the flight's arrival), else 8. For X hours, keep working, ask nothing, record each decision as `DECIDED:`, deploy, and park what stays the operator's for the window's end. Full rule: `docs/agent-rules/trigger-plane.md`.
- "kpi" (alone or as the whole request) means: "Report KPIs on your goal, basic numbers in a table and their evolution".
- "backlog" (alone or as the whole request) means: the table of the items next to do toward the goal, one row per item with value (P(it works) x the gain), cost in the session's scarcest resource, priority = value / that cost, velocity (value / the row's own remaining hours) beside it, ETA at each resource's measured velocity ("no velocity" when none is measured), and state, sorted by priority (when the AI budget binds, a `Value/AI%` column, Value divided by the AI % of the weekly limit the row still needs, ranks the queued rows of a session whose cost is AI budget, while a compute-bound session keeps ranking every row by value per CPU-hour and shows `Value/AI%` beside it; no cost cell is ever 0: a row another runner or the operator holds carries the AI and CPU it really costs), as one markdown table; under it the sufficiency verdict (the Value/day the ranked rows project to land over the next 24 h and the next 7 days against the target: SUFFICIENT or SHORT by the gap, with the stock in days, the calibrated projection and the rows it takes), and a SHORT verdict refills the backlog with new priced rows in the same turn, except that a refill whose rows have no measured ETA is not repeated (they are named instead) and families the designers report exhausted put the re-base question to the operator; tag every figure as measured or judged. Goal priorities weight the value (OPERATOR 2026-11-24, for all goals): when a goal lists sub-goals with "(Prio N)" numbers (higher = more urgent), an item's value counts at value x (its sub-goal's Prio / the goal's highest Prio); an item serving several sub-goals sums its parts; rank, Value/cost, Value/AI% and velocity use the WEIGHTED value, and backlog tables show the weight; a goal without Prio numbers weights everything x1.0.
- "velocity" (alone or as the whole request) means: the value delivered per day in the goal's unit (the backlog Value of the results that landed), over the last 24 h and the last 7 days plus one row per calendar day, beside the required realized velocity (the signed measured change, improvements and corrections apart), the calibration (forward estimate against realized, with the 3 biggest misses) and the in-flight velocity (each running item's value per day of its own remaining time); tag every figure as measured or judged. Goal priorities weight the value (OPERATOR 2026-11-24, for all goals): when a goal lists sub-goals with "(Prio N)" numbers (higher = more urgent), an item's value counts at value x (its sub-goal's Prio / the goal's highest Prio); an item serving several sub-goals sums its parts; rank, Value/cost, Value/AI% and velocity use the WEIGHTED value, and backlog tables show the weight; a goal without Prio numbers weights everything x1.0. Delivered, forecast and in-flight velocity count the weighted value; the realized change stays unweighted.

### When to read `CLAUDE.md`
Read only the section you need (search for its heading), never the whole file:

| When | Read |
|---|---|
| the request matches a playbook trigger ("own this PR", "accelerate CI", "bulk shorten", "clean disk", ...) | `CLAUDE.md` "Triggered procedures (load on demand)", then the `.claude/commands/*.md` file it names |
| merging, an Agent Review verdict, a MEDIUM deferral | `CLAUDE.md` "Git and PR discipline", then `.claude/commands/own-pr.md` "MEDIUM-Deferral Workflow" |
| the user says "kpi" | `docs/agent-rules/trigger-kpi.md` |
| the user says "velocity" | `docs/agent-rules/trigger-velocity.md` |
| the user says "backlog" | `docs/agent-rules/trigger-backlog.md` |
| a rule this file does not cover | the matching section of `CLAUDE.md`, and the page under `docs/agent-rules/` it names |
<!-- <<< hstack managed block <<< -->
