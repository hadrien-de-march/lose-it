# shellcheck shell=bash
# Agent-review POLICY — declared ONCE in hstack, propagated to every consumer.
#
# WHY THIS FILE EXISTS. Reviewer policy used to live inside `agent-review.sh`
# itself, so changing "which reviewers run" or "how hard they think" meant
# editing a 9,000-line managed script, cutting an hstack release, and syncing
# every consumer — for a one-word change. Worse, consumers drift: measured
# 2026-09-14, the same `AGENT_REVIEW_PRIMARY=codex` line was copy-pasted into
# 34 runner `.env` files across 9 hosts, invisible to everyone, and the fleet
# disagreed with itself about who reviews.
#
# MECHANISM belongs in the script; POLICY belongs here. hstack ships this file,
# `hstack sync` propagates it, and `agent-review.sh` READS it. Change a value,
# release, sync — every repo follows.
#
# PRECEDENCE, strongest first:
#   1. an environment variable (CI `env:`, a repository variable, an operator
#      shell) — the emergency lever, effective without a release;
#   2. this file, as shipped by hstack — the fleet default;
#   3. the script's own built-in fallback — only when this file is absent,
#      which is the case for a consumer that has not synced yet.
#
# FORMAT: `KEY="value"` lines only. It is PARSED, never `source`d — a managed,
# synced file that the review script EXECUTED would be a supply-chain surface.
# An unknown key is a loud refusal, not a silent no-op: a typo'd
# `AGENT_REVIEW_REVIEWRS=` that did nothing would leave an operator believing a
# policy was in force while it was not.

# The reasoning-effort CEILING for every review. An environment variable may
# LOWER it and can never RAISE it. Ordered weakest -> strongest:
# none minimal low medium high xhigh. Keep it to a value EVERY installed
# reviewer CLI accepts (codex none|minimal|low|medium|high|xhigh;
# grok and claude low|medium|high|xhigh).
#
# OPERATOR DIRECTIVE 2026-09-21: lowered high -> medium, for EVERY reviewer
# ("set MAX_EFFORT_REVIEW_AGENT to medium"). This reverses the 2026-09-20
# directive that had raised it medium -> high one day earlier.
# The ceiling is the only place that can RAISE the effort: because it is a
# maximum, setting CODEX_REVIEW_REASONING_EFFORT="high" in the environment while
# this said `medium` did NOT produce a high-effort review — it produced the log
# line `CLAMPING to the maximum` and a medium one. A repository variable cannot
# raise this either. LOWERING is different: an environment variable could lower
# it for one repo, but only this file lowers it for the whole fleet, so the
# fleet-wide directive lands here. `xhigh` remains deliberately NOT taken: it
# costs proportionally more on every review, and nothing has measured it to
# find more. Despite its codex-shaped name, CODEX_REVIEW_REASONING_EFFORT is the
# effort for the WHOLE cascade (agent-review.sh assigns it to
# AGENT_REVIEW_EFFORT), so this is one value for all reviewers, not a
# per-reviewer setting.
AGENT_REVIEW_MAX_EFFORT="medium"

# WHO reviews, in order. This is the ONLY reviewer knob: excluding a reviewer
# is simply leaving it out of the list.
#
# There is deliberately NO separate skip list. A skip knob and a cascade knob
# overlap completely, and two knobs that can contradict each other need a
# precedence rule between them — which is one more thing to get wrong for no
# capability gained. One list, one place.
#
# codex is BACK and LEADS (operator directive 2026-09-20), reversing the
# 2026-09-14 removal. That removal was never a judgement about codex's reviews
# — it was a quota fact, and the fact has expired: measured 2026-09-20,
# `codex exec` answers normally again (a probe returned its expected string in
# roughly five thousand tokens, where the same call had been returning "You've
# hit your usage limit").
#
# It leads rather than merely rejoining, on the same measurement. grok held the
# lead under the old policy because a separate subscription spends nothing from
# the others and fails fast when down — sound, but grok has stopped failing
# FAST: on 2026-09-20 it returned `invalid output (non-zero exit or non-JSON
# stdout)` on every observed review, so leading with it bought a wasted rung on
# each one and the verdict came from the rung behind it anyway. A leader is
# worth having only while it usually answers.
#
# grok stays in the cascade, second: a rung that fails is still worth a
# round-trip before a claude token is spent, and this order costs nothing extra
# on the day grok recovers. The claude subscriptions follow, each on its
# own token, so a quota-dead one costs a single round-trip and the next is
# tried.
#
# The KNOWN GAP this paragraph used to record -- `scripts/agent-review.sh`
# (hstack's own runner) re-appending codex as the TERMINAL rung under the
# 2026-09-12 codex-last policy, so codex's POSITION here was only advisory -- is
# CLOSED by the 2026-09-22 directive below: every copy of the script now runs
# this list in the order it is written, and the head of the list is the
# primary.
#
# If codex goes quota-dead again, the fix is to move it down this list or drop
# it. This paragraph used to add that there is no "enabled" flag and that
# absence is the only way to disable a reviewer. The founders' decision of
# 2026-12-16 (hstack#6573) amends that: AGENT_REVIEW_DISABLED_REVIEWERS, below,
# keeps a rung configured, credentials in place, while it is never probed nor
# invoked. Dropping a rung from this list still works as before.
#
# Whatever this list says, every Claude rung (claude, claude2, claude3,
# claude4) runs AFTER every other rung: the script moves them last and says so
# on the verdict (same decision, hstack#6573).
#
# OPERATOR RULING 2026-09-15: codexspark is REMOVED, not merely absent here.
# It never produced a review — `gpt-5.3-codex-spark` answers 400 "not
# supported when using Codex with a ChatGPT account" from the CLI (measured on
# a Mac and on a CI runner as the real runner user), so the separate spark
# quota the billing page shows is reachable from the Codex APP only. Its
# wiring is gone from the script; do not re-add it here.
#
# OPERATOR DIRECTIVE 2026-09-22: the canonical cascade for ALL hstack repos is
#   codex -> grok -> claude -> claude2 -> claude3 -> claude4
# with codex the primary. The script's built-in default (used only when this
# file is absent) carries the SAME list, so a not-yet-synced consumer and a
# synced one agree. The operator removed codex2 (a second ChatGPT account) on
# 2026-10-28, because that account no longer exists.
#
# claude4 is the FOURTH claude subscription, on
# CLAUDE_CODE_OAUTH_TOKEN_FALLBACK3. A runner without a rung's
# credential SKIPS that rung with a loud line naming the variable -- it never
# reuses another rung's account -- so on such a runner this list behaves
# exactly as it would without that rung.
#
# The rungs are FALLBACKS: a review stops at the first one
# that answers, so a consumer does not need budget for all of them. What it does
# need is room for a SECOND stage — otherwise one slow primary consumes the
# whole budget and the fallbacks this policy exists to provide can never run.
# Keep AGENT_REVIEW_TOTAL_TIMEOUT_SECONDS at least one stage above
# AGENT_REVIEW_REVIEWER_TIMEOUT_SECONDS, so a reviewer that burns its whole cap
# still leaves room for the next; the script says so, once and up front, when
# that is not the case.
AGENT_REVIEW_REVIEWERS="codex grok claude claude2 claude3 claude4"

# Rungs DISABLED: they stay configured (in the list above, credentials kept) and
# are never probed nor invoked; --healthcheck prints "<rung>: DISABLED
# (configured, not probed)" and the verdict names them. Founders' decision,
# 2026-12-16 (hstack#6573), which asked for a disabled state per rung.
#
# Unlike every other key here, the environment does NOT win: the disabled set
# is the UNION of this value and the environment's. A repository variable can
# disable a rung at once, and can never re-enable one this file disables,
# because a variable must not be able to put a suspended account back in
# rotation. An unknown name, or a rotation left empty, refuses the run.
#
# Empty by default: the decision treats every Claude rung alike, and the
# approval gate (a later row of the same programme) is what limits them. This
# is the lever that takes one account out, for example a suspended one.
AGENT_REVIEW_DISABLED_REVIEWERS=""

# Claude reviews one founders' approval is worth. Founders' decision, 2026-12-16
# (hstack#6573): every Claude rung (claude, claude2, claude3, claude4) is
# invoked only on a slot of an approval (a /approve-claude-reviews comment by
# the founders' account on the fleet ledger's open request), this many reviews
# per approval; the next review needs a new approval. With no approval left a
# review skips its Claude rungs, waits, and asks once.
#
# A CEILING: the environment may LOWER it, never raise it. Nothing turns the
# approval gate off.
AGENT_REVIEW_CLAUDE_GRANT_REVIEWS="20"
