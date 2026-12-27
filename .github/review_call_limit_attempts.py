"""Re-runs after GitHub's own call limit, which says nothing about a head: ``review.infra_rerun``'s
``free_call_limit_reruns`` of them per head (0 by default) leave ``max_attempts`` untouched.
"""

from __future__ import annotations

import re
from dataclasses import replace

import review_infra_rerun as rules

#: A verdict's line for GitHub's own limit, from ``agent-review-call-limit.py`` or a project's check of its CI token.
_CALL_LIMIT = re.compile(r"^(?:github|ci-token): QUOTA-REFUSED\b.*?\bresets at (\S+)")


def call_limit_keys(pr: rules.PullRequest) -> frozenset[str]:
    """The attempt keys of the resets that the call-limit verdicts on this head name."""
    keys: set[str] = set()
    for comment in (*pr.comments, *pr.reviews):
        verdict = rules.parse_verdict(comment)
        if verdict is None or verdict.sha != pr.head or verdict.label != rules.INFRASTRUCTURE:
            continue
        keys.update(f"reset:{rules.iso(rules.parse_time(found[1]))}"
                    for found in map(_CALL_LIMIT.match, rules.diagnostics(comment.body)) if found)
    return frozenset(keys)


def policy_for(pr: rules.PullRequest, policy: rules.Policy) -> rules.Policy:
    """``policy`` with one more attempt for each recorded re-run that is free on this head."""
    if policy.free_call_limit_reruns == 0:
        return policy
    free = min(len(rules.recorded_keys(pr) & call_limit_keys(pr)), policy.free_call_limit_reruns)
    return replace(policy, max_attempts=policy.max_attempts + free)
