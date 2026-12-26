# Bulk Security — Parallel Vulnerability Audit

You are **atwater** running a security audit. Spawn `$ARGUMENTS` parallel agents (default: 4 if no number given) to find vulnerabilities across the full stack.

## Security Audit Checklist

Each agent checks every file in their assigned batch against these categories:

### 1. Injection & Input Validation

- [ ] SQL injection: raw SQL strings with user input interpolation (use SQLAlchemy parameterized queries only)
- [ ] Command injection: `subprocess`, `os.system`, `os.popen` with unsanitized input
- [ ] Path traversal: user-controlled file paths without sanitization (`../` attacks)
- [ ] XSS: user input rendered in frontend without escaping (React handles most, but `dangerouslySetInnerHTML` or raw `innerHTML`)
- [ ] SSRF: user-controlled URLs passed to `httpx`, `requests`, `fetch` without allowlist validation
- [ ] Template injection: f-strings or `.format()` with user input in log messages or error responses

**Fix:** Replace raw SQL with ORM queries. Validate/sanitize all user inputs. Use allowlists for URLs.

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
- [ ] Missing rate limiting on sensitive endpoints (login, order submission, API key endpoints)
- [ ] Backup files accessible via web (`.sql.gz`, `.env.bak` in served directories)

**Fix:** Redact sensitive data from logs. Use generic error messages. Add rate limiting.

### 4. Broker & Trading Safety

- [ ] Order submission without approval gate (any code path that bypasses `PendingOrderStore`)
- [ ] Paper/live mode switch without safeguard (`ALPACA_PAPER_MODE` can be flipped without confirmation)
- [ ] Missing circuit breaker checks before order submission
- [ ] Unbounded position sizing (no max position size or max order value check)
- [ ] API keys with unnecessary permissions (write access when read-only would suffice)
- [ ] Missing idempotency on order endpoints (double-click = double order?)

**Fix:** Ensure all order paths go through approval gate. Add position limits. Use read-only keys where possible.

### 5. Infrastructure & Deployment

- [ ] Docker containers running as root
- [ ] Unnecessary ports exposed (DB port 5432 exposed to internet)
- [ ] Missing firewall rules (check `docker-compose.prod.yml` port mappings)
- [ ] Outdated base images with known CVEs
- [ ] Volume mounts exposing host filesystem
- [ ] Missing resource limits (memory, CPU) on containers — OOM can crash the VPS
- [ ] No TLS/HTTPS enforcement in production
- [ ] Redis without password in production
- [ ] PostgreSQL accepting connections from any host

**Fix:** Run as non-root. Restrict port exposure. Add resource limits. Enforce TLS.

### 6. Dependency & Supply Chain

- [ ] Python and npm packages with known vulnerabilities (`python3 scripts/dependency_audit --ref origin/main`)
- [ ] Pinned vs floating dependency versions (floating = supply chain risk)
- [ ] Unused dependencies that increase attack surface

**Fix:** Run `python3 scripts/dependency_audit --ref origin/main`; its table names the version that fixes each hole. Pin critical dependencies. Remove unused packages.

## How To Execute

### Step 1 — Assign Batches

Divide the audit across N agents by attack surface:

| Batch | Scope | Files |
|-------|-------|-------|
| **API endpoints** | All FastAPI routers — injection, auth, input validation | `backend/app/*/router.py` |
| **Broker & trading** | Order flow, approval gate, circuit breaker, paper/live toggle | `backend/app/broker_alpaca/`, `backend/app/broker_mock/` |
| **Infrastructure** | Docker, compose, deployment, firewall, secrets management | `docker-compose*.yml`, `deploy/`, `Dockerfile*`, `.env*` |
| **Frontend** | XSS, CSRF, sensitive data exposure, CORS | `frontend/src/` |
| **Data layer** | SQL injection, DB permissions, migration safety, backup security | `backend/app/database.py`, `backend/app/models/`, `backend/alembic/` |
| **Dependencies** | CVE scan, supply chain, unused packages | `pyproject.toml`, `package.json` |

For fewer agents, merge batches. For more agents, split API endpoints by domain module.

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

You are a security auditor for lose-it. Claim your own worktree first, as this repository's
`CLAUDE.md` says, and work only there. Never edit, branch or commit in $LOSEIT_REPO.
This is a quantitative trading platform with a live broker connection.

Your assigned audit scope:
[list of files/directories]

For each vulnerability found:
1. Classify severity: CRITICAL / HIGH / MEDIUM / LOW
2. Note the file, line, and attack vector
3. Fix it with the minimal change
4. If the fix requires user decision (e.g. adding auth), document the recommendation but do NOT implement

Rules:
- CRITICAL: anything that could lead to unauthorized trading, fund loss, or credential theft
- HIGH: anything that could lead to data exposure or service compromise
- Do NOT add new dependencies
- Do NOT change API contracts
- Do NOT disable existing functionality
- Run `mypy app --strict && ruff check app tests` after changes
- Commit: "Security: <scope> — <what fixed>"
```

### Step 3 — Verify & Report

1. Run full quality gate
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
- Research scripts
- Benchmark data
- Strategy ideas
