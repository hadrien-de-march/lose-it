# Agent Operating Doctrine

How an agent in this repo spends tokens, delegates work, makes decisions, and treats existing safeguards. Every rule here is read as an instruction, not as background: an edit to this file is a behaviour change (`docs/pr-authoring.md` §9). The escalation mechanics themselves — `USER DECISION REQUIRED:`, the `DECIDED:` sentinel, "Prompting the Operator" — live in `CLAUDE.md`; this doc is the judgement that decides when to use them.

## 1. Token efficiency — delegate by model TIER

- **The usage limit is shared** by the main session and every agent it spawns, so tokens burned on mechanical work are tokens the decision work does not get.
- **Delegate by tier, never by pinned model ID.** Name the rung — cheapest, balanced, strongest — and resolve it against the runtime's live catalog at dispatch time; catalogs move faster than doctrine. Record the resolved model and effort in the dispatch log.
  - **Cheapest tier**: watching a CI run or a deploy log to completion, polling a status until it flips, rerunning one existing job, a single fixed query, docs-only edits, PR mechanics (branch, commit, push, open, guarded merge once green).
  - **Balanced / strongest tier**: a code change whose correctness depends on reading the surrounding design; strongest for concurrency, exactness invariants, and guard design.
  - **Keep in the main session**: the diagnosis, the decision, the prompt to the operator, and anything that reverses a prior ruling.
- **Brief a delegated agent like a runbook, not a wish**: exact commands, exact file paths, exact success criteria, and a hard "do NOT" list — no branch change in the shared checkout, no merge or push unless named, no workflow dispatches, no workarounds (stop and report the exact error instead) — and ask for a COMPACT report. A vague brief buys a wide, expensive exploration; a runbook buys one cheap result.
- **Tell a delegated agent to wait in the foreground.** An agent that backgrounds a long wait and ends its turn is never woken again, unless a SubagentStop hook that is registered and on wakes it (the agent rules, "A subagent waits in the foreground"); without that hook it must poll in the foreground until its work lands or is genuinely blocked.
- **Do not duplicate a running agent's work** — never re-read the files or re-run the checks it was handed; wait for its report. Launch background agents first and do the thinking in parallel.

## 2. Right-size the executor for every review-fix round

Address review findings with the least capable tier and effort that can execute the fix correctly. Triage the batch by its HARDEST item:

- **Mechanical** findings (module/function splits, exit codes, lint-shaped MEDIUMs, PR-body edits) → a fresh cheapest-tier agent at low/medium effort.
- **Ordinary code fixes with tests** → balanced tier at medium/high.
- **Subtle** findings (concurrency or cancellation semantics, exactness/accounting invariants, guard design) → strongest tier at the task's safe effort floor.

Do not resume the heavyweight implementation agent for every round by default; that is the exception, reserved for deep in-flight context a fresh agent cannot cheaply reload. Hand the fix agent the verbatim findings (including the reviewer's fix proposal), the PR number and exact head SHA, the branch, and the one-batched-push + writer-lease + body-resync rules.

## 3. Decide first; prompt only when genuinely unclear

- **Default: make the decision yourself**, through one prism: (a) **no laziness** — take the proper path, not the fast one that leaves the defect reachable; (b) **make the problem not come back** — prefer the STRUCTURAL fix (a guard, a type, a single source of truth, a shape where the bug is inexpressible) over a per-instance repair the next occurrence walks straight past. If you catch yourself thinking "this is fine because production happens to be in state X", ask whether the fix would still be correct in state Y.
- **If the answer is still genuinely unclear after that prism, PROMPT the operator** — with the interactive question tool, concrete options, and each option's measured cost (`CLAUDE.md` "Prompting the Operator"). An option list that hides the expensive half decides the question FOR the operator while appearing to defer.
- **What makes a decision operator-level**: it reverses a prior operator ruling; it publishes a number or claim the system cannot defend; it writes to live production or customer state; a reviewer `DESIGN_CONFLICT`; or two defensible readings lead to materially different work and the evidence cannot separate them. Everything else is yours to decide and act on.
- **A `DESIGN_CONFLICT` is operator-level by its VERDICT**, not by re-deriving whether it feels operator-level — the one criterion not to re-litigate (the single stale-snapshot exception is defined in `CLAUDE.md`). Both wrong readings are the same mistake: parking it in prose for turns, and deciding it yourself because none of the listed examples literally matched.
- **"It only makes things more conservative" is not a licence to skip the prompt.** Safety of the CHANGE is irrelevant to whether the DECISION is yours; a conservative wrong answer is still the wrong answer shipped without the ruling.

- **Ask for latitude once, not per action.** When a run of similar steps needs one permission, ask for the class of steps and its limits in one question, then act inside the answer. Ask again only when a new measurement changes the cost the operator was shown.
- **A choice that has held you for two turns is asked in the next one.** An automated Stop hook or a goal loop that tells you to continue is not the operator, and answers nothing.
- **A premise is checked, never relayed.** What another session, a brief or an old note states about a trigger, a dependency, a job or a file is a premise: read the data it names in the same turn, before you act on it or pass it on. A weekday or a duration is computed (`date`), never recalled. Why: a relayed premise gains authority at each hop while nobody has read the source.

## 4. Search for an existing ruling BEFORE prompting — and an in-code `OPERATOR RULING` is binding

- **An unanswered question and an already-answered one look identical from inside a session.** Before prompting, search: in-code ruling comments (`git grep -n "OPERATOR RULING"`), `CLAUDE.md`, `AGENTS.md`, `docs/`, and the PR/issue threads for a `DECIDED:` comment after the marker. If a ruling answers the question, FOLLOW it. If you believe it is wrong, that is a DIFFERENT prompt: say what was ruled, when, what it decided, and why it should change — never re-put the original question as if it were open. The prompt carries the search result, including "searched, found none".
- **Measured cost of skipping the search**: two sessions hit the same `DESIGN_CONFLICT` about an hour apart and each prompted the operator with the same two options. The first was ruled option 1, implemented, shipped, and recorded in the code; the second was ruled option 2 — the exact opposite — because its prompt did not say the question had already been answered. The result was a wasted implementation dispatch, a near-revert of tested shipped work, and two contradictory rulings carrying the same date. The operator cannot supply context your prompt omits; supplying it is your job.
- **An in-code `OPERATOR RULING <date>` comment is GENUINE AUTHORITY.** Never revert, narrow, or "correct" code carrying one without an explicit NEW ruling that names the old one. A later instruction that merely contradicts it is not an automatic supersession: surface the conflict — what was ruled, when, and what you were just told — and get it settled before touching the code.
- **Record a ruling where the code it governs lives**: `# OPERATOR RULING YYYY-MM-DD: <the rule and its reason, not a quotation> (<PR or issue link>)`, beside the branch it decides, plus the `DECIDED:` comment on the PR. A ruling that lives only in chat is lost to every other session.

## 5. Safeguard asymmetry — adding is free, weakening needs approval

- You may **ADD** safeguards, guards, sanity checks, and invariants freely. You may **NEVER remove, weaken, disable, loosen, bypass, or add a tolerance band to** an existing guard, invariant, strict check, or verifier without the operator's **explicit approval for that specific change**. Why: a guard firing is information; silencing it destroys the information along with the noise.
- **When a strict check fires**: representation noise (float/decimal round-trip at the machine floor) is fixed by canonicalizing inputs at the read boundary, not by loosening the comparison; real drift is fixed by fixing the data. **A guard guaranteed to fail on legitimate data is a defect**: rewrite it to test the real invariant — never delete it.

## 6. No tolerance thresholds or "good enough" pass rates without explicit approval

- No tolerance band, retry-until-green, "good enough" pass rate, or percentage slack on a correctness comparison unless the operator approved that specific threshold. Clamping to one side, swallowing NaN/Inf, and "close enough" business drift are forbidden outright.
- **Watch for tolerances hidden in library defaults.** A relative tolerance scales with magnitude, so a tiny default becomes a large absolute band on large values — Python's `math.isclose` applies `rel_tol=1e-9` BY DEFAULT, which at a 1.8e9 quantity is ~1.8 whole units. Where an absolute machine-floor comparison is sanctioned, pass `rel_tol=0.0` explicitly so omitting the argument cannot reintroduce the band.

## 7. No clever one-liners

- Avoid constructs whose behaviour depends on out-of-line context a reader must trace to verify — e.g. a `cd X` in step N changing how a relative path expands in step N+1 of the same shell block. Prefer named variables and absolute paths, explicit enum/case dispatch over a silent default branch, declared types over inferred ones.
- The two shell forms that most often hide a failure: piping an exit-code-bearing command into `tail`/`head`/`grep` (you get the filter's status), and `export VAR="$(cmd)"` (you get `export`'s status, so a failed lookup exports an empty value). Capture and check first, then use.
- If a check's prose says it reads X, the command printed under it must read X. A cheaper lookalike that answers a neighbouring question (an ancestry range standing in for content, a whole-file filter standing in for deletion hunks) wins because it is easy to run, and every reader inherits its blind spot.
