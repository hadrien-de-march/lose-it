"""The launch gate's rule for the pinned reviewer of session reviews (docs/session-review.md).

The review job accepts a session review only when its one prompt is the template, on one model, with no other message.
So a launch of ``session-reviewer`` passes only as ``session_review.py prepare`` printed it, once, from the session that
prepared it, for a run that is open on this machine, and no message may be sent to a reviewer.
``agent_effort_gate.py`` loads this module for that agent type and for messages only, and refuses the launch when it
cannot be loaded or run.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from session_review_run import Run

AGENT_TYPE = "session-reviewer"
LAUNCH_TOOL, MESSAGE_TOOL = "Agent", "SendMessage"
MODEL, EFFORT = "opus", "medium"
#: The whole call; ``run_in_background`` changes when the session hears of the end, not what the reviewer reads.
ALLOWED = frozenset({"subagent_type", "model", "effort", "description", "prompt", "run_in_background"})
HOW = "Launch it exactly as `python3 scripts/session_review.py prepare` printed it, or push: the server reviews."


def session_problem(run: Run, session: object) -> str:
    """Why *session* may not start the reviewer of *run*, empty when it may.

    The one place that decides who starts a review: the session that prepared it, whose id is in the start record.
    """
    if session and session == run.session_id:
        return ""
    return f"review {run.run_id} was prepared by session {run.session_id[:8]}, and this is another one"


def launch_problem(fields: Mapping[str, object], session: object) -> str:
    """Why this launch of the reviewer is not the prepared one, empty when it is."""
    from session_review_brief import prompt_fields
    from session_review_run import OPEN, load

    if fields.get("model") != MODEL or fields.get("effort") != EFFORT:
        return f"the reviewer runs on {MODEL} at {EFFORT} effort only"
    extra = sorted(str(key) for key in fields if key not in ALLOWED)
    if extra:
        return f"the prepared call has no {', '.join(extra)}"
    named = prompt_fields(str(fields.get("prompt")))
    if named is None:
        return "its prompt is not the prepared one"
    run = load(named.run_id)
    if run.state != OPEN:
        return f"review {run.run_id} is already {run.state}"
    if fields.get("prompt") != run.prompt:
        return f"its prompt is not the one prepared for review {run.run_id}"
    if not (Path(run.brief_folder) / "INDEX.txt").is_file():
        return f"the brief of review {run.run_id} is gone (it is kept one day): abandon it and prepare again"
    return session_problem(run, session) or second_launch_problem(run)


def second_launch_problem(run: Run) -> str:
    """Why the one reviewer of *run* is already on its way, empty when this launch is the first; it takes the launch."""
    from session_review_run import first_launch
    from session_review_submit import reviewer_logs

    if reviewer_logs(run)[0] or not first_launch(run, time.time()):
        return (f"the reviewer of review {run.run_id} is already launched: wait for its end, or run `python3 "
                f"scripts/session_review.py abandon {run.run_id}` and prepare again (a launch that never started can be "
                "made again after two minutes)")
    return ""


def is_reviewer(target: object, transcript: object) -> bool:
    """Whether a message's target is a reviewer this session launched, by the harness's own facts file."""
    name = str(target or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", name) or not isinstance(transcript, str) or not transcript:
        return False
    main = Path(transcript)
    folder = main.parent if main.parent.name == "subagents" else main.with_suffix("") / "subagents"
    meta = folder / f"agent-{name[len('agent-'):] if name.startswith('agent-') else name}.meta.json"
    if not meta.is_file():
        return False
    document = json.loads(meta.read_text(encoding="utf-8"))
    return isinstance(document, dict) and document.get("agentType") == AGENT_TYPE


def refusal(tool_name: str, tool_input: object, session: object, transcript: object) -> str | None:
    """The refusal of a changed launch of the reviewer or of a message to one; None for everything else."""
    fields = tool_input if isinstance(tool_input, Mapping) else {}
    if tool_name == MESSAGE_TOOL and is_reviewer(fields.get("to"), transcript):
        return "a session reviewer takes no message: a second prompt makes its review void. Let it end, then push."
    if tool_name != LAUNCH_TOOL or fields.get("subagent_type") != AGENT_TYPE:
        return None
    problem = launch_problem(fields, session)
    return f"{AGENT_TYPE} launch refused: {problem}. {HOW}" if problem else None
