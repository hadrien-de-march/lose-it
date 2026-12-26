# Full rules: Headless Claude

Read this file before you add, schedule or raise any headless run, and again after a compaction. `hstack sync` renders it from hstack's `templates/agent-rules/`: change it upstream, never here. "This block" and "this file" in a rule below mean the hstack managed block of `CLAUDE.md`, which carries the core of each rule and points here.

### Headless Claude: ban risk
- **Headless Claude on a plan login is capped** (OPERATOR RULING 2026-12-18, DECIDED on hstack#6573). Why: automated PR reviews and headless loops on plan logins are the most commonly reported cause of account bans; the model does not matter, volume and pattern do.
- **What counts:** every headless run on a plan (subscription) login: `claude -p`, the Agent SDK, a loop, a scheduler or cron job, a room member driven by the CLI, an agent-review rung. Interactive sessions and their subagents are normal work, not automation.
- **The cap, per source:** at most 6 runs per hour and 20 per day, one at a time, at least 10 min apart, on one plan account only; never rotate accounts.
- **Bursts and overflow go to an Anthropic API key**, the sanctioned route for automation; with no key the work waits, never dropped and never re-sent. When the plan login reaches its weekly or 5-hour limit, the switch to the API key is automatic until the limit ends (founders' decision, 2026-12-23): a script starts its run with `bash scripts/claude-headless.sh -p …`, never `claude -p`. More plan usage needs the operator's explicit approval, asked before the run.
- **Polling never calls Claude:** a plain script polls (a mailbox, an API, a file) and Claude runs only when there is something new. Never re-send a brief to a Claude member. Never create or rotate accounts to dodge a limit.
- **API keys live only in the OS keychain or the CI secret store**, read at call time, never in a repository dotenv file: one consumer's settings refuse unknown keys, and every deploy broke while keys sat there.
- **An alert that a source passed its cap is acted on in the same turn:** slow the source or move it to the API key, and tell the operator.
