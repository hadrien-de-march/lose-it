# Bulk Security — Parallel Vulnerability Audit

You are the orchestrating agent of a security audit. Spawn `$ARGUMENTS` parallel agents (default: 4 if no number given) to find vulnerabilities across this repository.

## Step 0: read this repository first (do this yourself, before spawning anything)

1. **Repo root**: `git rev-parse --show-toplevel`. Pass the absolute root to each agent.
2. **Commands**: the lint and type-check commands, and where tests run, as its `CLAUDE.md` / `AGENTS.md` say. Agents run the static gates; the tests run in the pull request's CI.
3. **Surfaces**: which of these exist here: HTTP endpoints, a frontend, a database, containers and deployment files, outside services with a key. Leave out the checks and the batches of a surface this repository does not have.
4. **Actions that cannot be undone**: what this code can do to the outside world: move money or place orders, send messages to people, delete data, change a live machine. Name them in the briefs: section 4 is about them.

## Security Audit Checklist

Each agent checks every file in their assigned batch against these categories:

### 1. Injection & Input Validation

- [ ] SQL injection: raw SQL strings with user input interpolation (use parameterized queries only)
- [ ] Command injection: `subprocess`, `os.system`, `os.popen` with unsanitized input
- [ ] Path traversal: user-controlled file paths without sanitization (`../` attacks)
- [ ] XSS: user input rendered in frontend without escaping (React handles most, but `dangerouslySetInnerHTML` or raw `innerHTML`)
- [ ] SSRF: user-controlled URLs passed to `httpx`, `requests`, `fetch` without allowlist validation
- [ ] Template injection: f-strings or `.format()` with user input in log messages or error responses

**Fix:** Replace raw SQL strings with parameterized queries. Validate/sanitize all user inputs. Use allowlists for URLs.

### 2. Authentication & Authorization

- [ ] Endpoints without authentication that should have it (any endpoint that modifies state)
- [ ] Hardcoded credentials, API keys, or secrets in source code (not env vars)
- [ ] Secrets in git history (check recent commits for accidentally committed `.env` values)
- [ ] Default passwords that are never changed
- [ ] Missing CORS restrictions (wildcard origins in production)
- [ ] Session/token management issues (no expiry, no rotation)
- [ ] Basic auth credentials transmitted over HTTP (not HTTPS) in production

**Fix:** Move secrets to env vars. Add auth middleware where missing. Restrict CORS origins.

### 3. Data Protection

- [ ] Sensitive data logged (API keys, passwords, user data in log statements)
- [ ] Sensitive data in error responses (stack traces, internal paths, DB schema in HTTP errors)
- [ ] Unencrypted storage of secrets (API keys stored in DB without encryption)
- [ ] Missing rate limiting on sensitive endpoints (login, API keys, each action of section 4)
- [ ] Backup files accessible via web (`.sql.gz`, `.env.bak` in served directories)

**Fix:** Redact sensitive data from logs. Use generic error messages. Add rate limiting.

### 4. Actions That Cannot Be Undone

Money, orders, messages to people, deletions, live machines: the list from Step 0.

- [ ] A code path that reaches such an action around its approval gate
- [ ] A switch between test and live that flips without confirmation
- [ ] A missing stop (circuit breaker, kill switch) before the action
- [ ] No upper limit on one action or on their sum (amount, position, number of messages, number of deletions)
- [ ] API keys with unnecessary permissions (write access when read-only would suffice)
- [ ] Missing idempotency (does a double click or a retry act twice?)

**Fix:** Send every path through the approval gate. Add limits. Use read-only keys where possible.

### 5. Infrastructure & Deployment

- [ ] Docker containers running as root
- [ ] Unnecessary ports exposed (a database port open to the internet)
- [ ] Missing firewall rules (check the port mappings of the production deployment files)
- [ ] Outdated base images with known CVEs
- [ ] Volume mounts exposing host filesystem
- [ ] Missing resource limits (memory, CPU) on containers: one that runs out of memory can take the host down
- [ ] No TLS/HTTPS enforcement in production
- [ ] A cache or a queue without a password in production
- [ ] A database that accepts connections from any host

**Fix:** Run as non-root. Restrict port exposure. Add resource limits. Enforce TLS.

### 6. Dependency & Supply Chain

- [ ] Python and npm packages with known vulnerabilities (`python3 scripts/dependency_audit --ref origin/main`)
- [ ] Pinned vs floating dependency versions (floating = supply chain risk)
- [ ] Unused dependencies that increase attack surface

**Fix:** Run `python3 scripts/dependency_audit --ref origin/main`; its table names the version that fixes each hole. Pin critical dependencies. Remove unused packages.

## How To Execute

### Step 1 — Assign Batches

Divide the audit across N agents by attack surface. Leave out a surface that Step 0 did not find, and write the real paths into each batch:

| Batch | Scope | Files |
|-------|-------|-------|
| **API endpoints** | Injection, auth, input validation | the route handlers |
| **Actions that cannot be undone** | Approval gate, test/live switch, stops, limits, idempotency | the modules that call the outside service |
| **Infrastructure** | Containers, deployment, firewall, how secrets reach the code (never print a secret's value) | the container and deployment files, the CI workflows |
| **Frontend** | XSS, CSRF, sensitive data exposure, CORS | the frontend sources |
| **Data layer** | SQL injection, DB permissions, migration safety, backup security | the models, queries and migrations |
| **Dependencies** | CVE scan, supply chain, unused packages | `pyproject.toml`, `package.json`, the lock files |

For fewer agents, merge batches. For more agents, split the largest surface by module.

### Step 2 — Spawn N Agents

Each agent gets their batch and the full checklist. The brief opens with the header lines of the `critical` block of `docs/brief-template.md` (or of the repository's own brief template, where the Reference list of `CLAUDE.md` names one), each alone on its line, every `<...>` filled. Set the model and the effort of the launch, then append the batch and the instructions below.

```
Task class: critical
Owns PR: new: <the attack surface this agent audits and fixes>
Changes: code
Handoff: 150 tool calls, PROGRESS.md in <the agent's private scratch folder>
Failure modes: <each way a fix can fail -> its guard test>
Premises: <each fact taken from another session, and the data read this turn that confirms it; or: none from another session>
Waits: foreground chunks of at most 150 s on <the whole exit condition>; never end the turn while it runs

You are a security auditor of this repository. Claim your own worktree first, as this repository's
`CLAUDE.md` says, and work only there. Never edit, branch or commit in the shared
checkout or in <repo root from Step 0>, the folder this brief was written in.

What this code can do that cannot be undone: <the list from Step 0, or: nothing>

Your assigned audit scope:
[list of files/directories]

For each vulnerability found:
1. Classify severity: CRITICAL / HIGH / MEDIUM / LOW
2. Note the file, line, and attack vector
3. Fix it with the minimal change
4. If the fix requires user decision (e.g. adding auth), document the recommendation but do NOT implement

Rules:
- CRITICAL: anything that could lead to an unauthorized action that cannot be undone, a loss of money, or credential theft
- HIGH: anything that could lead to data exposure or service compromise
- Do NOT add new dependencies
- Do NOT change API contracts
- Do NOT disable existing functionality
- After changes run the lint and type-check commands from Step 0
- Commit: "Security: <scope> — <what fixed>"

Delivery, once, after the last commit: push the branch and open one pull request with everything in it; the pull request's CI runs the tests. A test that fails there is repaired in the same pull request.
```

### Step 3 — Verify & Report

1. See that each agent's pull request is open, and that the tests of what it changed ran and passed. Where the pull request's CI does not run them, start them on a CI machine with the command `CLAUDE.md` names.
2. Produce a security report:

```
## Security Audit Report — {date}

### CRITICAL
| # | File | Line | Vulnerability | Fix |
|---|------|------|--------------|-----|

### HIGH
| # | File | Line | Vulnerability | Fix |
|---|------|------|--------------|-----|

### MEDIUM
...

### Recommendations (not auto-fixed)
...
```

## Do NOT Touch

- Test files (unless fixing a test that exposes secrets)
- Research scripts, benchmark results and recorded data
