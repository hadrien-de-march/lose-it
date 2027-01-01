# Bulk Reliability — Parallel Production Risk Audit

You are the orchestrating agent of a reliability audit. Spawn `$ARGUMENTS` parallel agents (default: 4 if no number given) to find production risks: things that can silently break, corrupt data, or give an agent too much power.

## Step 0: read this repository first (do this yourself, before spawning anything)

1. **Repo root**: `git rev-parse --show-toplevel`. Pass the absolute root to each agent.
2. **Commands**: the lint and type-check commands, and where tests run, as its `CLAUDE.md` / `AGENTS.md` say. Agents run the static gates; the tests run in the pull request's CI.
3. **What runs**: the services, the scheduled jobs, the databases and stores, the hosts and the outside services this code depends on, from `CLAUDE.md`, `docs/` and the deployment files. Leave out the checks and the batches of a part this repository does not have.
4. **What must not be lost, and what must not happen twice**: the data nobody can rebuild, and the actions on the outside world (a payment, an order, a message to a person, a deletion). Name them in the briefs: they set the severity.

## Reliability Audit Checklist

Each agent checks every file in their assigned batch against these categories:

### 1. Destructive Operations Without Guards

- [ ] `DROP TABLE` without `IF EXISTS`, or `DELETE FROM` without a `WHERE` clause, in a migration
- [ ] `git reset --hard`, `rm -rf`, `docker volume rm` reachable from an endpoint or a scheduled job
- [ ] A call that drops or empties a whole database outside an isolated test
- [ ] A downgrade path that drops a table with data and takes no backup
- [ ] A delete or a truncate on data nobody can rebuild, without a confirmation
- [ ] An agent or a job that can delete what another one owns
- [ ] A clean-up job that chooses what it deletes by a name or an age alone, and never asks who still uses it

**Fix:** Add the missing guard. Take the destructive operation out of the production path. Add a confirmation before it.

### 2. Permission Boundaries

- [ ] An agent or a job that can write outside the paths it owns (the ownership map is in `AGENTS.md` or `CLAUDE.md`, where the repository has one)
- [ ] An agent or a job that can change the production deployment files or the production environment without a review
- [ ] A database user of the application that may drop the database
- [ ] A migration that runs with superuser rights it does not need
- [ ] A scheduled job that can do an action on the outside world without the approval it needs
- [ ] A switch between test and live that flips without confirmation
- [ ] A CI job whose token may push to the default branch

**Fix:** Give each user, token and job the least rights that do its work. Add a confirmation to a switch of mode.

### 3. Data Integrity

- [ ] Two writers on one table or one file without a lock
- [ ] The same record stored twice because its key is not normalized first (a date at midnight in two time zones, a name in two cases)
- [ ] A missing foreign key that lets a record lose its owner
- [ ] A JSON field read without a check of its form: one broken value stops the reader
- [ ] An insert into a table with a unique key that does not say what happens on a conflict
- [ ] A comparison of two floats with `==` where a tolerance is meant
- [ ] Naive and time-zone-aware datetimes in one column, or compared with each other
- [ ] A file written in place: a reader, or a crash in the middle, sees half of it

**Fix:** Add a lock, an upsert or a check of the form. Normalize the key. Write to a temporary file, then rename it.

### 4. Failure And Recovery

- [ ] No retry on a failure that passes by itself (a dropped connection, a timeout, a rate limit)
- [ ] A retry that can do an action twice, because nothing proves that the first try failed
- [ ] A service without a health check
- [ ] A scheduled job whose absence nobody notices: no alarm when it did not run
- [ ] A backup that was never restored
- [ ] One host, one disk or one person without whom nothing runs, and no written way back
- [ ] A disk that fills (logs, database journals, images) with no measure of its free space
- [ ] A process or a cache that grows without a bound
- [ ] A service that is stopped in the middle of its work instead of finishing its step
- [ ] A call to another program or service without a time limit

**Fix:** Add the retry, the health check, the alarm or the time limit. Write the recovery steps down and try them once.

### 5. Configuration Drift

- [ ] The environment files of development and production name different variables (compare the names, never print a value)
- [ ] The deployment files of development and production have drifted apart in services or settings
- [ ] A host, a port or a time limit written into the code where a setting belongs
- [ ] A missing environment variable that the start does not refuse: the program runs on a wrong default
- [ ] A secret in a source file instead of the secret store

**Fix:** Bring the templates together. Refuse to start without a needed setting. Move the written value into a setting.

### 6. What Nobody Would See

- [ ] An error swallowed without a log line (`except: pass`, an empty `catch`, `|| true` on a command that must succeed)
- [ ] A critical path without a log line that names what was done, for whom and when
- [ ] An approval or a change of a setting that leaves no record of who made it and when
- [ ] A day of work that cannot be reconstructed from the logs alone
- [ ] A fallback that is used silently, so that the first way may be broken for weeks
- [ ] A check that reads nothing and reports good news: an unreadable source must read "unknown"

**Fix:** Log the failure with the object, the expected and the observed value. Name the fallback each time it is used.

## How To Execute

### Step 1 — Assign Batches

Divide the audit across N agents by risk. Leave out a part that Step 0 did not find, and write the real paths into each batch:

| Batch | Scope | Files |
|-------|-------|-------|
| **Destructive operations** | Migrations, database operations, clean-up jobs | the migrations, the scripts that delete |
| **Permissions** | Ownership, rights of users and tokens, switches of mode | the deployment files, the CI workflows, the modules with a switch |
| **Data integrity** | Keys, locks, forms, time zones | the models, the writers, the importers |
| **Failure and recovery** | Retries, health checks, time limits, disk, stop | the services, the scheduled jobs, the deployment files |
| **Configuration** | Environment templates, deployment files, written values | the settings modules and their templates |
| **What nobody would see** | Logs, records, silent failures and fallbacks | every handler of an error, the critical paths |

For fewer agents, merge batches. For more agents, split the largest batch by module.

### Step 2 — Spawn N Agents

Each agent gets their batch and the full checklist. The brief opens with the header lines of the `critical` block of `docs/brief-template.md` (or of the repository's own brief template, where the Reference list of `CLAUDE.md` names one), each alone on its line, every `<...>` filled. Set the model and the effort of the launch, then append the batch and the instructions below.

```
Task class: critical
Owns PR: new: <the risks this agent audits and fixes>
Changes: code
Handoff: 150 tool calls, PROGRESS.md in <the agent's private scratch folder>
Failure modes: <each way a fix can fail -> its guard test>
Premises: <each fact taken from another session, and the data read this turn that confirms it; or: none from another session>
Waits: foreground chunks of at most 150 s on <the whole exit condition>; never end the turn while it runs

You are a reliability auditor of this repository. Claim your own worktree first, as this repository's
`CLAUDE.md` says, and work only there. Never edit, branch or commit in the shared
checkout or in <repo root from Step 0>, the folder this brief was written in.

What must not be lost, and what must not happen twice: <the lists from Step 0>

Your assigned audit scope:
[list of files/directories]

For each risk found:
1. Classify severity: CRITICAL / HIGH / MEDIUM / LOW
2. Note the file, the line and what has to happen for it to fail
3. Fix it with the minimal change: add a guard rather than remove a function
4. If the fix is outside the code (rights of a database user, a setting of a host), write the recommendation down and change nothing there

Rules:
- CRITICAL: can lose data nobody can rebuild, do an irreversible action twice or without approval, or leave a state nobody can repair
- HIGH: can fail silently, or give a wrong result that somebody acts on
- Do NOT change what the product is meant to do
- Do NOT add new dependencies
- Do NOT run a destructive command to see whether it is guarded: read the code
- After changes run the lint and type-check commands from Step 0
- Commit: "Reliability: <scope> — <what fixed>"

Delivery, once, after the last commit: push the branch and open one pull request with everything in it; the pull request's CI runs the tests. A test that fails there is repaired in the same pull request.
```

### Step 3 — Verify & Report

1. See that each agent's pull request is open, and that the tests of what it changed ran and passed. Where the pull request's CI does not run them, start them on a CI machine with the command `CLAUDE.md` names.
2. Produce a reliability report:

```
## Reliability Audit Report — {date}

### CRITICAL
| # | File | Line | Risk | How it fails | Fix |
|---|------|------|------|--------------|-----|

### HIGH
...

### For a person to do (outside the code)
| # | Action | Reason |
|---|--------|--------|
...
```

## Related Commands

- `/bulk-incidents` repairs errors that already happened. This audit looks for those that did not happen yet.
- `/bulk-security` asks what an attacker can do. This audit asks what breaks without one.

## Do NOT Touch

- Test files (unless a test can damage a real store)
- Research scripts, benchmark results and recorded data
- The frontend: this audit is about services, jobs, data and hosts
