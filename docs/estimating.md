# Estimating a task before launching it: AI budget, CPU-hours, value

This guide covers what a session estimates before it launches work: the **AI budget** of an agent task, its
**CPU-hours**, and its **value**. It is the method, not the numbers: each repository fills the reference tables
below from its own measurements, because another repository's figures describe another workload.

A research board or backlog that has its own pricing guide keeps it; this file covers the launches that guide
does not price.

## Units and tags

- **AI** in % of the WEEKLY limit, because that is the limit a session is budgeted against.
- **CPU** in CPU-hours (grant x wall), because a grant held idle still blocks the next job.
- **Value** in the goal's own unit (money, KPI rows cleared, % of the weekly limit saved), so rows compare.

Every figure carries one tag, so a reader knows how far to trust it:

| Tag | Meaning | What to write beside it |
| :-- | :-- | :-- |
| **M** | measured | the source: the command, the transcript or the ledger, and the date |
| **C** | computed from measured numbers | the formula and the inputs |
| **J** | judged | the reason, in one clause |

An untagged figure is read as **J**, because nobody can tell where it came from.

## The method: reference-class forecasting

1. Find the measured class the task belongs to (same kind of work, model and effort).
2. Start from that class's actuals, not from a feeling about the task, because feelings run short.
3. Adjust for the scope, and say which way and why.
4. Write the estimate down before the work, so the next retrospective can compare it with the actual.

## 1. AI budget

### 1a. What a point costs

Weekly % = (input + cache_write + 5 x output + 0.0135 x cache_read) / 3.40 M tokens, the fit of
`scripts/claude_usage_burn_model.py` (fitted 2026-10-23, RMS 0.18 point). Measure a session's burn per hour with
`python3 scripts/claude_usage_burn.py gauge --session <id>`, and a run with
`python3 scripts/claude_usage_burn.py agents --session <id>`, which prints each subagent's weekly % for its whole run.
Never convert tokens by hand, because the fit is the only calibrated conversion.

Fable draws on its own weekly pool: overall % = Fable-pool % ÷ 2 + non-Fable %. Estimate a Fable launch in BOTH
units, because the Fable cap is checked on the Fable pool.

When the fit is redone (`python3 scripts/claude_usage_burn.py calibrate --weekly-percent <P> --week-resets-at <instant>`
with the usage view's reading, or `calibrate --from-desktop-history`), re-read the tables below in the new unit and
note the date: a table priced under an old fit is not comparable with a new actual.

### 1b. A run costs what its length costs

Price a subagent run by its expected length in turns, because every turn re-reads the whole context.

- Measured 2026-11-19 in a consumer repository (**M**, 642 Opus subagents over 7 days): about 0.4 % of the weekly
  limit per 100 turns, flat across efforts (0.37 % at medium, 0.37 % at high, 0.41 % at xhigh).
- In that sample the mean cost per agent rose with effort (0.36 % at medium, 0.49 % at high, 0.63 % at xhigh)
  because harder tasks got a higher effort and ran longer. That is selection, not a price per effort: a higher
  effort does not make the same task cost more per turn.
- A higher effort saves few review rounds. Measured 2026-12-03 in a consumer repository (**M**, merged PRs of Opus
  agents, 354 at high and 477 at medium, compared at equal PR size): high took 0.19 fewer rounds per PR for about
  0.15 % of the weekly limit more. The gain sat between 100 and 1,000 changed lines (0.26 to 0.27) and was nil below
  100. The cost of a round itself was not counted, and harder tasks got high more often, so read it as a direction.

Re-measure the per-100-turns rate in your own repository before relying on it, because model, context size and
cache behaviour all move it.

### 1c. Reference classes: one subagent run

With the `retro` group, measure the class instead of filling it by hand. Before a launch, run

```
scripts/retrospective estimate --class critical --model opus --effort high [--like "<what the agent will do>"]
```

It reads the Claude subagent runs of the last 7 days (or a stored collection, `--collection FILE`), keeps the runs
of the launch's class (the brief's `Task class:` line, the launch model family, the launch effort), and prints their
nearest-rank P50 and P90 in % of the weekly limit and in turns, then the `Estimate:` line of step 6. A class of
fewer than 5 runs gives NO figure (UNMEASURED, exit 3) and lists the neighbouring classes: pick one, and say which
in the brief. Exit 1 means the figure is printed but part of the collection was not measured (stderr names what). `scripts/retrospective reference-classes --write` regenerates every class as a table between two
marker lines of the guide the repository owns (`retro.estimating_doc`; `docs/retrospective.md`, section 14).

**The `Estimate:` line is the class's figure, never a hand guess.** Measured 2026-12-08 in a consumer repository
(**M**, 146 briefs): hand-written lines read 0.48 of the real cost at the median and 16 % landed within ±25 %; the
class median read 0.96, and 36 % landed. One class spreads about 2x between its p25 and p75, so about a third within
±25 % is what one figure can reach: a miss on one run is not a wrong class. To grade a class, replay it forward only,
each run judged by runs that finished before its launch, because a class that contains the run flatters itself.

Without the group, fill this table from your own retrospective (one row per model, effort and kind of task). Until
a row is measured, its cells read `unmeasured`, never a borrowed number.

| Kind of task | Model / effort | Agents | % per agent (mean) | % per 100 turns | Measured on |
| :-- | :-- | --: | --: | --: | :-- |
| docs | `<model / effort>` | `<n>` | `<M>` | `<M>` | `<date, source>` |
| read-only investigation | `<model / effort>` | `<n>` | `<M>` | `<M>` | `<date, source>` |
| reviewed code, one PR | `<model / effort>` | `<n>` | `<M>` | `<M>` | `<date, source>` |
| mechanical (PR mechanics, staging) | `<model / effort>` | `<n>` | `<M>` | `<M>` | `<date, source>` |

Example of the shape, measured 2026-11-19 in a consumer repository (**M**): one reviewed-code PR on Opus / high
cost 0.76 % and 0.88 %; a docs task on Sonnet / medium cost 0.10 %; several deferred fixes chained into one 3-hour
run cost 1.69 %.

### 1d. Reference classes: a main thread

Fill this table the same way. A main thread re-reads its context at every turn, so its cost tracks turns, not
output.

| Session | Model / effort | Turns | % of the weekly limit | % per 100 turns | Measured on |
| :-- | :-- | --: | --: | --: | :-- |
| `<session>` | `<model / effort>` | `<M>` | `<M>` | `<C>` | `<date, source>` |

Example, measured 2026-11-19 in a consumer repository (**M**): four main threads at xhigh cost 0.27 to 0.46 % per
100 turns; output was 17 to 38 % of their cost, and subagents were about 85 % of the sessions' total burn. So an
estimate of a piece of work is mostly an estimate of its subagents.

### 1e. The steps

1. **Name the task class**: mechanical, investigation or critical, the classes of the managed block's subagent rules,
   because the class sets the model and effort ceiling.
2. **Take the reference figure** of the task's class (model, effort, kind) from 1c: the command's when it gives one,
   else the mean of the nearest row.
3. **Scale by the scope**: number of PRs x the one-PR figure. A class mean already contains the review rounds its
   agents ran; if your task expects more rounds, say how many you assume. Any departure from the class's figure is
   named on the `Estimate:` line, in its parentheses.
4. **Prefer splitting to stretching**: one agent per PR. A chained run re-reads a growing context at every turn,
   so it costs more than the PRs it replaces (the example in 1c: 1.69 % against 0.76 to 0.88 % for one PR).
5. **Check the pool**: a Fable launch draws on the Fable pool at twice the overall rate; read the session's Fable
   burn against its cap first, because the cap, not the overall, is what refuses the launch.
6. **Write the estimate down** in the launch announcement and, alone on a line, in the agent's prompt:

   ```
   Estimate: 0.8 % AI, 0 CPU-h (critical, opus/high, 1 PR, 2 review rounds)
   ```

   One line in a fixed shape, so a retrospective can read it and compare it with the agent's measured spend.

Percentiles (P50, P90) per class need more runs than a mean; publish them only once each class has enough
measured runs to support them, and say how many.

## 2. CPU-hours

| Kind of work | Where the actuals are | Estimate from |
| :-- | :-- | :-- |
| a research lane or walk | the research board, if the repository has one | the board's guide, corrected by its measured actual ÷ estimate ratio |
| a local test run | the host-compute admission ledger (grant x wall) | the wall of the last run of the same test selection |
| a CI run | GitHub job walls | the last runs of the same job on the same runner pool |
| heavy work on a shared host | that host's compute ledger | the last run of the same job |

Until a repository joins these sources into one record, take the last measured run of the same job, name it, and
tag the estimate **M** (same job) or **J** (a different job, say which), because a CPU guess with no named run
cannot be checked.

## 3. Value

The rules are the "backlog" trigger's, in the managed block; this is the worksheet. Fill every line, because a
blank line hides an assumption.

| Line | What to write |
| :-- | :-- |
| 1. The goal's unit | money per month, KPI rows cleared, % of the weekly limit saved, CPU-hours saved |
| 2. The incumbent | the best alternative already confirmed, and its value in that unit |
| 3. The gain if it works | max(0, candidate − incumbent): marginal, never from zero |
| 4. P(it works) | a measured base rate of the same kind of work where one exists (name it), else judged with the reason |
| 5. Confidence step | for unconfirmed money: confidence after − confidence before, on the board's ladder |
| 6. Value | line 4 x line 3 (x line 5 when the row confirms unconfirmed money) |
| 7. Cost | section 1 (AI %) and section 2 (CPU-h), in the session's scarcest resource |
| 8. Priority | line 6 ÷ line 7 |

- A row that only decides what to do next is priced as P(the decision changes) x the gain of changing it, because
  a decision that would not change is worth nothing.
- A cost-saving task (a cheaper agent mix, a faster CI) is valued in the resource it saves per week. Its P is the
  share of past findings of that kind that were verified; with no history yet it is judged, and says so.

## 4. Keeping the estimates honest

1. The estimate is written before the work (the `Estimate:` line, or the board's cost cell), because an estimate
   written after the fact only restates the actual.
2. The retrospective measures the actual and reports actual ÷ estimate per reference class.
3. A class whose ratio stays away from 1 gets its reference row corrected here, with the date and the source,
   because a biased row keeps mispricing every launch that starts from it.
4. Until a retrospective generates the tables of section 1, they are edited by hand, each cell with its date and
   source.
