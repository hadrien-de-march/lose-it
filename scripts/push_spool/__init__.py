"""The shared push spool: an agent submits its commit and ends; a scheduled tick pushes it (guide: docs/push-spool.md).

A push takes minutes (the pre-push guard set waits for a CI runner) and an agent may be stopped before it ends: the push
then dies with it. Here the agent's last steps are: commit, ``submit``, end the turn. ``tick``, run every minute by a
service, starts one worker per branch; the worker pushes through ``pr-push.sh`` with every guard, under the pull
request's writer lease, and records the result. No model runs at any step.
"""
