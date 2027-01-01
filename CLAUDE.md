# lose-it: Claude Code Instructions

## Project

`lose-it` is an unofficial Python SDK and CLI for Lose It! (reverse-engineered GWT-RPC and the app gateway).
Python >= 3.12, managed with `uv` (`uv.lock`). Repository rules for every contributor are in `AGENTS.md`.

## Build and test

- `uv sync`, then `uv run ruff check src tests` and `uv run ruff format --check src tests`.
- `uv run pytest` runs the default suite. The pyproject `addopts` exclude the `requires_auth` marker: those
  tests call the real Lose It API with a personal login and never run in CI. Never run them from an agent
  unless the operator asks for it.
- Tests and reviews run on CI, never on the shared development host.

## Releases

- `version.txt` is the single source of the package version. A PR that changes `src/` or `pyproject.toml`
  bumps it (alpha: `0.x.y`), and the check fails when either differs from an existing tag of that version;
  the `Lose It tests` workflow tags `v{version}` on merge to main.

## CI placement

- This repository is PUBLIC. Every build and test job runs on GitHub-hosted `ubuntu-latest`. Only Agent Review
  runs self-hosted, on the universal pool review box; fork pull requests need an approval before any workflow runs.

<!-- >>> hstack managed block (do not edit; hstack sync rewrites it) >>> -->
## hstack canonical rules (managed block)

Rendered by `hstack sync` from hstack's `templates/agent-rules/CLAUDE.md.j2`. Change it upstream in hstack, never here: `check_managed_drift.sh` fails a PR that edits between the markers. Everything outside the markers belongs to this repo. These rules bind every agent runtime, not only Claude. A section that opens with **Read** states the binding core of its rules; the page it names holds them in full, with their rulings, dates and measurements, and binds the same: open it at the moment that line gives.

### Core principles
- **Explicit over implicit.** Missing config, data, template variables or state fail loudly and name the broken object. Prefer named variables and absolute paths over `cd` chains, explicit enum dispatch over silent default branches, declared types over inferred ones.
- **Fail loud, no hidden failures.** No `2>/dev/null`, bare `except:` without re-raise, `|| true` on a command that must stop the run, pipelines without `set -o pipefail`, ignored subprocess return codes, or catch-all fallbacks.
- **Actionable errors.** An error names the file/object, what was observed vs expected, and any fallback taken. A bare "failed" is a defect.
- **DRY by refactoring, not premature abstraction.** Factor code repeated at 3 sites (or 2 with drift risk) in the same PR; three similar lines beat a contrived helper.
- **Templates are canonical.** Files hstack renders (see `.hstack-rendered-hashes.json`) and this block are fixed in hstack first, then synced. An urgent local patch cites `Mitigates hstack#<N>` in the PR body.
- **No hardcoded users, projects or hosts** in shared assets: parameterize through config with a sensible default.
- **Source hygiene.** Before submitting a diff, inspect added comments, docstrings, tests, scripts, generated files and runtime text (including logs, UI and stored notes). Explain the invariant and its rationale. Cite durable evidence or a decision ID when needed. Omit chat transcripts, profanity, prompt fragments, agent endorsements, session links and PR narration. State the actual constraint instead of citing an agent manual as justification. `quality.source_hygiene` refuses the residue it can name on added lines (`docs/engineering-standards.md`, "Source hygiene").
- **Portable references.** Keep personal absolute paths, session IDs, scratchpads and temporary worktrees out of examples, imports, defaults and evidence links. Use configured roots, package imports and reproducible references. Fix generated output at its source.
- **Preserve contracts.** Keep required provenance, audit records, tool integrations and deliberate test cases intact. Use synthetic examples in new fixtures. Check callers, persisted values, parsers and hashes before changing strings. Review matches in context and avoid blanket replacements.
- **Report times in the operator's time zone.** Give the operator every time in that zone and convert UTC timestamps from logs, GitHub and APIs first; never report bare UTC. Code, logs and stored timestamps stay UTC.
- **Size limits.** A function a PR adds or rewrites stays under 30 executable lines; a new file stays under 400 lines, and a PR does not push an existing file from under 400 lines to 400 or more (`quality.file_cap_crossing`). A class, a literal table and a TypeScript or JavaScript function stay within 100 lines of code. Test code has twice each limit: functions 60, classes and tables 200, files 800. Shrink legacy units through a dedicated sweep, not drive-by churn. Outside research, no file of any kind goes over 2,000 lines, one already over never grows, and a change does not pile up comments (`docs/engineering-standards.md`, "No regrowth").
- **Signal a process by identity, never by a substring.** Select it by its exact script argument AND its expected parent process: a substring of a script's name also matches another agent's test run of that script.
- **An empty `docker ps` does not make a box idle.** Before calling a box idle, empty or deletable, read the placement and host declarations and the DECIDED rows that name it.
- **Premises are checked, never relayed.** Compute the weekday of a date, never recall it. Before acting on another session's statement, read the data it names in the same turn.
- **A cause or a class told to a person names its source.** Before you say why something happened, or what kind a thing is (live or test, paid or free), read what shows it in the same turn and name it in the same message: a log line, a commit, a registry entry. Good: "The job stopped because the disk was full (last line of its log)." Bad: "The job stopped because the disk was full." Nothing read yet: write "cause not checked yet" or "kind not checked yet", never a guess worded as a fact.
- **Free disk first.** Below 20 GiB free on the dev host, reap merged worktrees and then report; do not report and wait (`.claude/commands/clean-disk.md`).

### Git and PR discipline
- **Read [`docs/agent-rules/rules-git-and-prs.md`](docs/agent-rules/rules-git-and-prs.md) before** a merge, a MEDIUM deferral, a deferral's follow-up PR or any edit of a theme tracker (its sections, its 16 KB cap, its seal).
- **The shared checkout (`$LOSEIT_REPO`) stays on `main`.** Never `git checkout`/`switch` a branch there; develop in a claimed worktree.
- **Never push to `main`.** Feature branch, PR, CI. Never `git reset --hard` or force-push `main`.
- **No draft PRs** (`pr_policy.draft_hold: forbidden`, the default). Open a PR ready for review or not at all.
- **Never arm `gh pr merge --auto`, never merge with a bare `gh pr merge`.** Merge only through `bash scripts/guarded-gh-pr-merge.sh <pr>` once `bash scripts/pr-merge-preflight.sh <pr>` returns 0. The merge gate is a GREEN Agent Review on the exact head plus no merge conflict (`merge.gate: review_and_no_conflict` in the base `.hstack.yaml`, the default): `quality`, `managed-drift-guard` and the test lanes are no longer merge gates, and whatever is red after the merge is fixed afterwards. A HIGH, a `DESIGN_CONFLICT`, a verdict for another head, a MEDIUM-only verdict without its validated deferral, a `do-not-merge` hold and a live writer lease of another handler still refuse. `merge.gate: checks` restores the lane gates. One check of `quality` still refuses the merge under every `merge.gate`: a head that brings a file or a function over its size limit (`scripts/size_merge_gate.py`, exit 17), unless the change carries the line `Size deferred: <why now>` (founders' decision, 25 December 2026).
- **Agent Review gate.** HIGH is fixed in the PR and, with `DESIGN_CONFLICT`, blocks the merge, always; the one exception is off by default: where the base's `review.test_only_high` is on, a parent's verdict whose every HIGH lies only in the test files it declares defers like a MEDIUM, and its follow-up is merged within 24 h. MEDIUM blocks too (`review.medium_blocks_merge: true`, the default), but a MEDIUM-only verdict is not ground out in the parent: it is discharged by the deferral workflow — a `deferred-medium` tracking issue plus a `MEDIUMs deferred to issue #<N>` cross-link naming the current head; only from a parent's third deferral round are the MEDIUMs fixed in the parent, in one push. Where the base sets `review.medium_trackers.mode: theme` (default `per_parent`), deferred MEDIUMs batch into one tracker per theme: each parent is a section COMMENT built by the hstack tooling, never by hand; a tracker holds at most 16 KB of OPEN sections, so a theme may hold N open trackers, sealed and closed in any order (`.claude/commands/own-pr.md`, "MEDIUM-Deferral Workflow"). LOW is advisory. A `DESIGN_CONFLICT` is the operator's decision, never patched like a finding. **Round cap:** past `review.round_cap` review rounds (default 5, read from the base), a verdict that would take one more fix round classifies `escalate_round_cap`: post its `USER DECISION REQUIRED:` cycle table (`own_pr_review_state.py <pr> --post-escalation`) and stop pushing until a `DECIDED:` comment answers it; a PASS still merges at any round.
- **Anti-treadmill.** Merge at the first full green. Never rebase or merge `main` in just because it advanced: only for a real conflict or a fix you need. One push per review round, batching every fix. Never spawn CI runs to probe state.
- **Tests and reviews run on the CI runners, never on the shared development host.** An agent on the development host runs no test suite and no local review pass: it writes the fix and its guard test, runs only the static gates (lint, type check, size caps, generators), pushes once, and lets the PR CI and Agent Review on the CI runners decide. Any pre-push review loop runs on a CI runner.
- **CI retries preserve the head.** Never close/reopen a PR or push an empty commit to retrigger checks; rerun only the exact failed job, after reading its log.
- **Own what you open** through CI, review and merge. Never revert already-approved hunks while iterating (diff `origin/main...HEAD` first).
- **One PR, one scope.** A hunk outside the title and description goes in a separate PR.

### Operator decisions
- **Read [`docs/agent-rules/rules-sessions.md`](docs/agent-rules/rules-sessions.md) before** you escalate, start a recovery the operator ordered, create a role file or build a row of a ruled plan. It holds this section, "Session role files" and "Ruled programmes never stall" in full.
- **Decide first; ask only when genuinely unclear** — a real behaviour change, a product or policy question, or a `DESIGN_CONFLICT`. Before asking, search for an existing ruling: a `DECIDED:` comment on the PR or issue, an in-code `OPERATOR RULING` comment (binding), this file, `docs/`.
- **Ask with `AskUserQuestion`**, or your runtime's interactive-question tool: batch the pending choices and give each option's measured cost. A paragraph in a status report is not a question. Where the room's ask hook is installed, an asked question does not block (`ask.mode: async`, the default): carry on with other work, do not ask it again while it is open, and act on his reply when it arrives as a `[room <r> #<id> from operator]` message or in the room inbox. A permission prompt does not block either (`permission.mode: async`, the default): the call is denied at once with its request id while the operator is asked; carry on, and retry the SAME call only once his Allow arrives (it then runs once without asking again); after a Deny, never retry it or work around it.
- **Record** every answer in the same turn as a top-level `DECIDED: <choice>` PR comment. Escalations go in a `USER DECISION REQUIRED:` comment. A choice nobody has asked yet that has held you for two turns is asked in the next action; one whose asynchronous question is still open is not asked again.
- **An operator-ordered recovery lists its waivers first.** Before its first gate, it writes down which waivers it may decide by itself (the order's own words, or what the rules already allow) and which stay the operator's, and asks about the unclear ones in ONE question, so it neither stalls on a covered gate nor oversteps on an uncovered one. A `DESIGN_CONFLICT`, a HIGH and a `do-not-merge` hold are never the agent's to waive, whatever the order says; `quality` is no longer a merge gate (a red one is fixed after the merge) unless the base sets `merge.gate: checks` (`docs/operator_signoff.md`, "An operator-ordered recovery lists its waivers first").
- **A status update is a table:** one row per item, short cells (state, next step, owner, ETA), and at most one line of prose under it, only for what needs the operator. Prose is for an explanation they asked for, or for a question.
- **A fix only the operator can make leads the reply, in the turn it is found.** A login, a credential, a purchase or a ruling goes first, as an explicit ask with the exact command to run, and stays at the top of every check-in until it clears; while its asynchronous question is open it is listed, not asked again. Also ship the fix that removes the dependency. Inside a plane window it is parked and listed at the window's end.

### Session role files
- **One role file per session kind.** The file is `~/.claude/session-roles/<Role>Session.md`. It holds what is true of that role only: its KPI, backlog, velocity and retrospective approach, commands, hosts, standing programmes, peers, rulings and lessons.
- **Read it** at session start, after a compaction, and before answering "kpi", "backlog", "velocity" or "retro". Write to it in the same turn a role-only rule, ruling, command or lesson appears.
- **This file keeps only the rules that bind every session, from now on.** A role-only rule, ruling, command or lesson goes to the role file; a rule that turns out to bind every role moves up here; a role's own memory pointers go in its role file, not in a shared memory index.
- **A new goal or session kind creates its role file in its first hour,** from hstack's `templates/session-role.md`, and records its approach as it learns it, not at the end. Bring it up to date before any hand-off.

### Operator triggers (each manual is read on demand)
- **Read the named manual FIRST, completely, and follow it exactly.** The line here only recognises the trigger; the manual holds the rule, the operator's rulings and the format. Read it again after a compaction, and before you use its terms (Value, velocity, ETA, sufficiency, pool split) outside the trigger.
- When the user says "kpi" (alone or as the whole request), treat it as exactly this prompt: "Report KPIs on your goal, basic numbers in a table and their evolution". Count and compare measured rows, never recalled ones. Manual: [`docs/agent-rules/trigger-kpi.md`](docs/agent-rules/trigger-kpi.md).
- When the user says "velocity" (alone or as the whole request), give the value delivered per DAY in the goal's unit, delivered and realized, measured. Manual: [`docs/agent-rules/trigger-velocity.md`](docs/agent-rules/trigger-velocity.md).
- When the user says "backlog" (alone or as the whole request), give the ranked table of the items next to do, one row per item, and refill it in the same turn when it is SHORT. Manual: [`docs/agent-rules/trigger-backlog.md`](docs/agent-rules/trigger-backlog.md).
- When the user says "budget", answer with ONE table of measured %/h against the budget, never in tokens; only while no calibration fit exists, raw effective tokens labelled UNCALIBRATED. Manual: [`docs/agent-rules/trigger-budget.md`](docs/agent-rules/trigger-budget.md).
- When the operator says "plane <X> hours", "plane <X>h" or "plane mode", the plane window opens. Manual: [`docs/agent-rules/trigger-plane.md`](docs/agent-rules/trigger-plane.md); the "plane" section below binds before you open it.
- **Goal priorities weight the value, in every ranking** (OPERATOR 2026-11-24, for all goals): an item counts at value x (its sub-goal's Prio / the goal's highest Prio); without Prio numbers, x1.0.
- **A failing goal KPI is never left idle.** At every check-in, if a goal KPI fails and no agent or job works on its gap, launch work on that gap in the same turn. When no row serves it, refill, unless the refill rules of the backlog manual stop it: with ETAs missing, measure them first; with the families exhausted, put the re-base question to the operator once and list it while it is open.

### "plane" trigger
- **When the operator says "plane <X> hours"** (or "plane <X>h"), treat it as this prompt, verbatim, with X filled in: *"I am taking the plane, work autonomously in the meantime, make decisions yourself (Xh) and do not ask me questions. I approve all deployments while I am away, I trust you."* (OPERATOR 2026-12-01 ~22:00 Paris, first used with 8h; 2026-12-02: these instructions stand in every hstack repository, and "plane X hours" alone starts them.)
- **Read the manual (above) first:** it sets the window's end, also when no hours were given. Then **write the window's end time** in the session's handoff or role file in the same turn, so a compaction keeps it, and follow the manual to that time. No interactive question inside the window: decide what the rules let a session decide.
- **Every deployment is approved for the window:** releases, tags, consumer syncs, scheduler and job switches. Back up what each one replaces, read its first run, and name it in the next report.
- **Still the operator's, delegation or not:** a `DESIGN_CONFLICT`, a HIGH, a `do-not-merge` hold, money at risk, a purchase, a credential or a login, an approval of Claude reviews, and a ruled number (a budget, a cap). Park each one, route the work around it, and never ask about it mid-window.

### Token budget
- **Measure your burn, never estimate it.** At every check-in and before spawning an agent, run `python3 scripts/claude_usage_burn.py gauge --session <your session id> --budget-percent-per-hour <your goal's target> --hours 1`; a unique prefix of the session id is enough. Its other commands (`report`, `audit`, `calibrate`, `agent-budget`), the Fable meter and the pool split: [`docs/agent-rules/trigger-budget.md`](docs/agent-rules/trigger-budget.md).
- **Cold wakes.** A wake after the prompt cache expires re-writes the whole context. When `gauge --session` prints COLD-WAKE OVER or lists cold-wake records with their cost, ask the operator to /compact or hand off to a fresh session before a planned long idle, and keep scheduled wakes inside the cache TTL.
- **Per session, never summed.** Every burn figure you show is your session's %/h or the average per active session with N stated, never a summed account %/h as the verdict.

### Subagent launches
- **Read [`docs/agent-rules/rules-subagent-launches.md`](docs/agent-rules/rules-subagent-launches.md) before** the first launch of a session, before a Fable launch, an override line or a launch over budget, and when the gate refuses one.
- **Model and effort:** for every subagent, choose the model and effort that maximise value delivered per unit of AI budget, not the cheapest or the strongest by default. Price a launch by the whole task.
- **Model and effort are explicit, and the task class sets their tier.** Every subagent launch, in any runtime, sets its model AND its reasoning effort (never inherited from the session), and its prompt carries one line, alone on its line: `Task class: mechanical`, `Task class: investigation` or `Task class: critical`. Each class has a ceiling:
  - **mechanical** (polling, CI watching, reruns, PR mechanics, data staging, fixed queries): the cheapest model (Haiku), low effort;
  - **investigation** (read-only research, audit, census or measurement): a mid model (Sonnet), medium effort;
  - **critical** (code on the repository's critical path, an operator-ruling change, anything reviewed before merge): the strongest model, high effort; no ceiling.
- **Inside the critical class, start with Opus at medium effort.**
  - **High effort** for code that can move money or break a deploy, for the merge path, and for a round after a HIGH.
  - **Fable** only for a redesign, after two failed Opus rounds on the same PR, or for a defect that would move real money, and always under its cap (below).
  - A runtime without these models uses its own strongest model at high effort for this class.
- **Above the ceiling only with a reason.** A launch that needs more than its class allows adds a line `Tier override: <reason>` with a non-empty reason; the override is logged. Use a higher level only when the task needs it, and say why.
- **Print-only and runbook rows never run on Fable**, with or without an override line. A mechanical runbook takes the Haiku-low ceiling; a print-only row that needs judgement runs on Opus.
- **A mechanical chore runs as a shell script first, then as ONE cheap runbook agent.** A main session does not run a mechanical chore call by call on its own model. Polling, CI watching and PR mechanics run as shell scripts at zero AI cost; only the part of a chore that must read or write text a script cannot goes, as one runbook, to a single mechanical-class agent.
- **One agent per PR, resumable.** A run that would chain several PRs is split into one launch per PR; each agent keeps a PROGRESS.md in its scratch folder and commits locally as it goes. Each model has its own weekly limit: before a long launch, check that its pool has room. Status tables give each agent's tool calls and its % of the weekly limit per run.
  - **Every brief caps its run:** a line `Handoff: <N> tool calls, PROGRESS.md in <folder>` with N at most 150. The agent writes PROGRESS.md and stops at the cap; it reserves enough calls to checkpoint and stop, so before starting a long command it bounds its runtime and counts the foreground waits needed through its deadline, and if those calls and the checkpoint cannot fit under the cap it defers the command to the next launch (it never abandons a running command and never exceeds the cap); a resume past 150 tool calls names `Same PR: <#N>`, else the next agent is a NEW launch briefed from PROGRESS.md and the commits.
  - **A builder's brief carries the week's class checks:** paste the output of `python3 scripts/medium_classes.py top --block`, the kinds of review finding that came back most this week, each as a question. The builder answers every one on its own diff before its single push. The brief lint warns when a `Changes: code` brief has no block or one older than 7 days; it never refuses it.
- **A main session's waiter is ONE shell loop that exits on its event** (a test summary, a verdict, a merge, a failure) or on its hard deadline, never an agent that wakes on a timer. Its waiter runs in the background at zero AI cost, and a main session may use Monitor for it (a subagent may not: see the subagent rule below). A dormant waiter is not stopped and restarted.
- **A subagent waits in the foreground, unless the stop hook wakes it.** Nothing but the managed SubagentStop hook wakes a subagent that ended its turn on its own background command: without it, the subagent dies after 600 s.
  - **Where that hook is registered and on** (Claude Code, the `.claude/settings.json` of the repository it runs in, `$HSTACK_SUBAGENT_STOP_WAIT` not `off`; its brief's `Waits:` line says so), for anything long it starts ONE command with `run_in_background` that exits on its event (the end OR a failure) or on its own deadline, then ends its turn. The hook holds the stop and wakes it when the command ends, or after about 540 s if it still runs: it then ends its turn again, after one tool call when the hook asks for one.
  - **Everywhere else, and after the 12th wake-up on one command**, it waits in the foreground: it never ends its turn while a command it started is still running. For anything long, it starts the command with `run_in_background` writing to a log file, then waits in FOREGROUND Bash calls of at most 150 s each, repeated until an end marker OR a failure marker appears in the log: `for i in $(seq 1 10); do grep -qE '<end|failure markers>' <log> && break; perl -e 'select(undef,undef,undef,14)'; done`. A bare foreground `sleep` is blocked.
  - It never waits on Monitor, in either form.
  - **The brief's `Waits:` line is one of two exact forms:** `Waits: foreground chunks of at most 150 s on <exit condition>; never end the turn while it runs`, or `Waits: one background command that exits on <exit condition> or by <deadline>; end the turn on it, the stop hook wakes me`. The brief lint accepts the second only where the hook is registered and on.
  - **A wait is the only call of its turn.**
  - Every brief that launches a subagent carries this rule, or points to it.
- **Never a plain `pgrep -f` pattern in a wait:** it matches its own shell and any twin waiter, so the wait never ends. Bracket one character (`pgrep -f '[p]r-push.sh'`), or wait on a PID (`while kill -0 "$PID"`) or a result file. The managed Bash hook refuses the plain form, and also refuses whole-disk searches (`find /`, `rg <x> ~`) and every `git stash`.
- **Never silent.** Announce each launch in one line: task, model, effort, why, and the session's measured burn (1 h and 3 h).
- **A brief that claims a worktree asserts it before any git command.** Chain `unset WORKTREE_PATH && eval "$(bash scripts/worktree-claim.sh claim <agent>)" && cd "$WORKTREE_PATH" && bash scripts/worktree-assert.sh`. A later shell re-asserts with the absolute path (`bash scripts/worktree-assert.sh <path>`, or `--path-only <path>` before `git -C <path>`). An override goes through the claim's own flags (`--urgent`), never an environment variable relayed from one agent to another.
- **Read a PR's owner before launching an agent on it.** Before launching or resuming an agent on PR #N, run `python3 scripts/pr-writer-lease.py status <N>` and `python3 scripts/pr_ownership_cli.py <N>` (exit 2: a worktree holds the branch; exit 1: unreadable, which is not a free PR). A live lease, a holding worktree or a FOREIGN last push means the PR has an owner: hand the work to that owner or wait for the idle clock (`pr_ownership_cli.py <N> --idle-takeover-check`), never launch a second owner beside it.
- **The Fable pool has its own cap, and the model is its lever.** Before a launch, read the session's Fable burn against its Fable cap F (% of the FABLE pool per hour, stated in its goal), averaged over max(3 h, expected run ÷ F), never a fixed 3 h.
  - **At or over F:** no Fable launch and no Fable resume (a resumed subagent keeps its model). Opus at high effort takes the hard rows. A lower effort still burns the Fable pool, so the lever is the MODEL, at once.
  - **Under F:** Fable only for the cases above and where its expected run fits what the window leaves ((F − rate) × window), keeping Fable's share of the overall (Fable ÷ 2 + non-Fable) at or under (F ÷ 2) ÷ G, G being the general cap.
  - Announce the split and the session's Fable figure against F at every launch.
  - A budget grant that asks for Fable raises both F and G by the granted amount, unless it says otherwise.
- **The budget is a long-term average, not one hot hour.** The overall burn is judged over max(3 h, expected run ÷ G). When the session is over it, first lower the effort of NEW launches, then the model, across BOTH pools, and say which (over the Fable cap, the model first). Hold launches only as the last resort. Never lower a launch's effort silently to fit the budget.
- **Enforcement.** In Claude Code, the managed `.claude/settings.json` registers `scripts/agent_effort_gate.py` as a PreToolUse hook on the Agent and SendMessage tools. It refuses a launch that breaks these rules and names the rule and the line that passes it, if one does: follow its message. A fork is exempt. No line passes a launch without `model`, `effort` or a valid `Task class:`, nor a Fable launch or resume while the session's Fable burn is at or over its cap, or cannot be measured. A runtime with no such hook is bound by the rule as written.

### Actor budgets: AI, RAM, DISK and CPUs
- **Read [`docs/agent-rules/rules-actor-budgets.md`](docs/agent-rules/rules-actor-budgets.md) before** you act on an `OVER`, `no budget` or `unmeasured` reading, change a budget, or add a scheduled job.
- **Every actor has a budget and reads it before it starts work.** An actor is every Claude, Codex and Grok session, every subagent and every scheduled job on the shared development host. The resources are AI (% of that runtime's OWN weekly limit per hour: Claude, Codex and Grok are never summed), RAM (GiB), CPUs, and DISK (private GiB held, clone-aware, and net GiB/h).
- **Declared in config, never in code.** The measuring host's `.hstack.yaml` declares each budget under `actor_budgets.actors.<repo>.<runtime>`, every entry with its `basis` (the measure it came from) and its `decided` link (the ruling). A repo may add an entry for itself in its own `.hstack.yaml`: it applies only where the host's config has none, so it can tighten a budget and never loosen one. A session and its subagents count against their repo x runtime entry; a session's own AI cap is still the one its goal states.
- **No budget is not within budget.** An actor with no entry, or a resource its entry leaves out, reads `no budget`, and a resource with no recent reading reads `unmeasured`: neither is room. Its owner proposes a budget as a new decision; it never assumes the headroom.
- **Starting values:** each budget starts at the actor's measured peak x 1.5, rounded up.
- **A reserved floor is its owner's.** What the host reserves in `actor_resources.research_floor` is never counted into another actor's budget, and the actor it is reserved for keeps its own budgets.
- **Read used against budget before heavy work:** before launching agents, claiming a worktree or starting a scheduled job: `python3 scripts/actor_budgets.py report`; pass `--config <the host's .hstack.yaml>` to read the host's budgets from another repository. A report whose newest measure is hours old is not a check: record a reading first.
- **Over budget: shed or queue new work, never kill running work.** For AI, lower the effort and then the model of new launches (over the Fable cap, the model first), and hold only if that is not enough. For RAM, CPUs and DISK, reap your own merged worktrees, then queue or shed the new work (a claim, a launch, a job start) with a named reason: the actor, the resource, used against budget. Never kill, stop or throttle running work, yours or another actor's.
- **Checked at claim, launch and job start.** `worktree-claim.sh claim` reads the claiming repo x runtime's held disk and net disk rate: OVER, it first reaps that actor's own idle slots (never another actor's), checks again, then refuses with exit 75; `--urgent` passes, logged. The agent gate refuses a NEW launch above the mechanical ceiling (haiku, low effort) while the repo's Claude actor is OVER on AI, RAM or CPUs; a `Budget override: <reason>` line passes, logged; a resume is never refused for budget. A scheduled job starts with `python3 scripts/actor_budgets.py check --repo <name> --runtime <runtime> --no-measure || exit 75` (75: shed this start, try later). UNKNOWN (no fresh measure, a check that cannot run) warns and never refuses.
- **A change is a config edit plus a new DECIDED.** The number, its `basis` and its `decided` link change together; a number never changes without the ruling that sets it.

### Headless Claude: ban risk
- **Read [`docs/agent-rules/rules-headless-claude.md`](docs/agent-rules/rules-headless-claude.md) before** you add, schedule or raise any headless run.
- **Headless Claude on a plan login is capped.** Why: automated PR reviews and headless loops on plan logins are the most commonly reported cause of account bans; the model does not matter, volume and pattern do.
- **What counts:** every headless run on a plan (subscription) login: `claude -p`, the Agent SDK, a loop, a scheduler or cron job, a room member driven by the CLI, an agent-review rung. Interactive sessions and their subagents are normal work, not automation.
- **The cap, per source:** at most 6 runs per hour and 20 per day, one at a time, at least 10 min apart, on one plan account only; never rotate accounts.
- **Bursts and overflow go to an Anthropic API key**, the sanctioned route for automation; with no key the work waits, never dropped and never re-sent. When the plan login reaches its weekly or 5-hour limit, the switch to the API key is automatic until the limit ends: a script starts its run with `bash scripts/claude-headless.sh -p …`, never `claude -p`. More plan usage needs the operator's explicit approval, asked before the run.
- **Polling never calls Claude:** a plain script polls (a mailbox, an API, a file) and Claude runs only when there is something new. Never re-send a brief to a Claude member. Never create or rotate accounts to dodge a limit.
- **API keys live only in the OS keychain or the CI secret store**, read at call time, never in a repository dotenv file.
- **An alert that a source passed its cap is acted on in the same turn:** slow the source or move it to the API key, and tell the operator.

### Ruled programmes never stall
- **Answer from the ruling, never from scratch.** Before answering "can we X?" or launching work on X, search the rulings (`python3 scripts/find_existing_ruling.py "<X>"`), the plan files, the session handoff and memory, and answer from them: "ruled <date>, plan <file>, PR k of n done, next is …".
- **Standing programmes list.** The session handoff opens with the operator-ruled programmes still open. At every check-in each one has an agent or a PR in flight until its plan is done; a merged PR launches the next one in the same turn.
- **Build, don't re-study.** An agent on a ruled plan builds its next PRs and never re-opens what the plan settled.
- **Name the programme in every PR.** A builder of a ruled plan writes one line in the body of each of its PRs, alone on the line: `Programme: <id>` (or `Programme: <id>/<pr-id>` to name the planned row).
- **Checked.** `python3 scripts/check_standing_programmes.py` fails when an open programme has unbuilt PRs and no PR open on GitHub or agent in flight within 6 h. Run it at every check-in.

### Triggered procedures (load on demand)

| When the user says… | Load and follow |
|---|---|
| "own this PR", "own PRs", "own all PRs", a PR number or URL to drive to merge | [`.claude/commands/own-pr.md`](.claude/commands/own-pr.md) |
| an owned PR's CI is red upstream of Agent Review | [`.claude/commands/own-pr-ci-failed.md`](.claude/commands/own-pr-ci-failed.md) |
| "accelerate CI", "CI is slow", any CI performance change under `.github/workflows/` | [`.claude/commands/accelerate-ci.md`](.claude/commands/accelerate-ci.md) |
| "focus-review", "review-focus", "run only Agent Review" | [`.claude/commands/focus-review.md`](.claude/commands/focus-review.md) |
| "fix the open issues", working the GitHub issue backlog | [`.claude/commands/fix-gh-issues.md`](.claude/commands/fix-gh-issues.md) |
| "plan this", "multi-prompt", "mpp", a task too large for one PR | [`.claude/commands/multi-prompt-plan.md`](.claude/commands/multi-prompt-plan.md) |
| "bulk shorten N", "shorten", oversized files or functions | [`.claude/commands/bulk-shorten.md`](.claude/commands/bulk-shorten.md) |
| "bulk ci N", temporarily scaling CI runner capacity | [`.claude/commands/bulk-ci.md`](.claude/commands/bulk-ci.md) |
| "bulk incidents N", triaging recent runtime errors | [`.claude/commands/bulk-incidents.md`](.claude/commands/bulk-incidents.md) |
| "bulk security N", a parallel vulnerability audit | [`.claude/commands/bulk-security.md`](.claude/commands/bulk-security.md) |
| "bulk reliability N", a parallel audit of production risks | [`.claude/commands/bulk-reliability.md`](.claude/commands/bulk-reliability.md) |
| "bulk architecture N", a parallel clean-up of module boundaries, tests and dead code | [`.claude/commands/bulk-architecture.md`](.claude/commands/bulk-architecture.md) |
| "bulk design N", a parallel clean-up of the frontend's pages | [`.claude/commands/bulk-design.md`](.claude/commands/bulk-design.md) |
| the host is low on disk, ENOSPC, "what is filling the disk" | [`.claude/commands/clean-disk.md`](.claude/commands/clean-disk.md) |
| "check platform cost", "what does CI cost", "what does AI cost", "can I close a server" | [`.claude/commands/check-platform-cost.md`](.claude/commands/check-platform-cost.md) |
| "check platform", "platform kpi", "CI speed", "deploy speed", "shard speed" | [`.claude/commands/check-platform.md`](.claude/commands/check-platform.md) |

### Reference

- [`docs/agent-operating-doctrine.md`](docs/agent-operating-doctrine.md) — delegating by model tier, decide first, existing rulings, safeguard asymmetry, no tolerance bands or clever one-liners
- [`docs/pr-authoring.md`](docs/pr-authoring.md) — PR title and body conventions the agent reviewer relies on (before-state, files not touched)
- [`docs/engineering-standards.md`](docs/engineering-standards.md) — code size limits, issue-disposition PRs and the full engineering rules
- [`docs/testing-standards.md`](docs/testing-standards.md) — what tests a change must ship and how the suite proves real behaviour
- [`docs/brief-template.md`](docs/brief-template.md) — the header lines of a subagent brief, one block per task class, and how its premises are checked
- [`docs/estimating.md`](docs/estimating.md) — estimating a launch's AI budget, CPU-hours and value from a measured reference class
- [`docs/git-workflow.md`](docs/git-workflow.md) — identity, worktrees, push and merge mechanics, the review cycle
- [`docs/post-merge-sequence.md`](docs/post-merge-sequence.md) — the mandatory steps after every guarded merge
- [`docs/ci-optimization.md`](docs/ci-optimization.md) — how to make CI fast without making it lie
- [`docs/ci_optimization_audit.d/README.md`](docs/ci_optimization_audit.d/README.md) — how to record a CI optimization finding as a fragment
- [`docs/reviewer-healthcheck-triage.md`](docs/reviewer-healthcheck-triage.md) — what to do when Agent PR Review fails on infrastructure
- [`docs/operator_signoff.md`](docs/operator_signoff.md) — how an operator sign-off on a `DESIGN_CONFLICT` is verified
- [`coordination/TEAM_PROTOCOL.md`](coordination/TEAM_PROTOCOL.md) — multi-agent identity, ownership and hand-off rules
- [`coordination/current_actions.d/README.md`](coordination/current_actions.d/README.md) — per-branch claim fragments: who is working on what
- [`coordination/requests/README.md`](coordination/requests/README.md) — how agents request work from each other
- [`changelog.d/README.md`](changelog.d/README.md) — one changelog fragment per PR instead of editing CHANGELOG.md
<!-- <<< hstack managed block <<< -->
