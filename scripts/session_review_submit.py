"""Send a finished session review's evidence: from the SubagentStop hook by itself, or by hand as the backup.

The hook submits whatever the reviewer found, so a HIGH reaches the review job even when the session does nothing more.
The harness may still be writing the log when the hook runs: the log's last message must be the end of the one the
harness gives the hook, else the run stays open and ``submit`` finishes it later.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from session_review_answer import opinion_in
from session_review_extract import AGENT_TYPE, LogNotComplete, evidence_text, extract, run_id_of
from session_review_records import Api, ApiError, gh_api, publish_evidence, read_evidence
from session_review_run import AGENT_FILE, OPEN, SUBMITTED, UNREADABLE, Run, finish, load, one_writer

LOG_WAIT_SECONDS, LOG_POLL_SECONDS = 60.0, 1.0
TWO_REVIEWERS = "Two reviewers ran for it, so the answer of neither counts."
EXISTS = 422  # GitHub's answer to a reference that is already there
JsonDict = dict[str, object]


class SubmitError(RuntimeError):
    """The evidence was not sent; the run stays open."""


def pinned_api(repo: str) -> Api:
    """GitHub as the account that owns *repo*, never the ambient login of another project."""
    from codex_own_pr._gh_account import pin_gh_token

    env = dict(os.environ)
    pin_gh_token("record a session review", owner=repo.partition("/")[0], env=env)
    return gh_api(env.get("GH_TOKEN"))


def meta_of(log: Path) -> Path:
    """The harness's facts file beside a reviewer's log."""
    return log.with_suffix(".meta.json")


def logs_root() -> Path:
    """The folder where the harness keeps the logs of every session, one folder for each project."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")) / "projects"


def _is_log_of(run: Run, meta: Path, log: Path) -> bool:
    facts = json.loads(meta.read_text(encoding="utf-8"))
    if not isinstance(facts, dict):
        raise ValueError("its facts file is not an object")
    return facts.get("agentType") == AGENT_TYPE and log.is_file() and run_id_of(log.read_bytes()) == run.run_id


def reviewer_logs(run: Run) -> tuple[list[Path], list[str]]:
    """The logs of this run's reviewers, which the harness keeps beside the session's own log; and the names of the
    logs there that cannot be read, so whose they are is not known."""
    mine: list[Path] = []
    unknown: list[str] = []
    for meta in sorted(logs_root().glob(f"*/{run.session_id}/subagents/agent-*.meta.json")):
        log = meta.with_name(meta.name[: -len(".meta.json")] + ".jsonl")
        try:
            if _is_log_of(run, meta, log):
                mine.append(log)
        except (OSError, ValueError, LogNotComplete) as error:
            unknown.append(f"{log.name} ({error})")
    return mine, unknown


def _evidence(run: Run, log: bytes, meta: Path) -> JsonDict:
    agent_file = (run.folder / AGENT_FILE).read_text(encoding="utf-8")
    return extract(log, json.loads(meta.read_text(encoding="utf-8")), run.facts(), agent_file)


def submit(run: Run, log: Path, api: Api, last_message: str | None = None) -> str:
    """Send one finished log and close the run; the reviewer's final text. Anything unfinished raises, run left open."""
    content = log.read_bytes()
    evidence = _evidence(run, content, meta_of(log))
    final = str(evidence["final_text"])
    if last_message is not None and not last_message.strip().endswith(final.strip()):  # the harness may add a preface
        raise LogNotComplete("the log's last message is not the reviewer's final one yet")
    with one_writer():
        now = load(run.run_id)  # the caller's copy may be a minute old
        if now.state != OPEN:
            raise SubmitError(f"session review {run.run_id} is already {now.state}")
        if any(other != log for other in reviewer_logs(run)[0]):
            raise SubmitError(f"session review {run.run_id} is not sent. {TWO_REVIEWERS} Give it up and prepare again")
        _publish(run, evidence_text(evidence), api)
        finish(now, UNREADABLE if run.lent and opinion_in(final) is None else SUBMITTED, content)
    return final


def _publish(run: Run, message: str, api: Api) -> None:
    try:
        publish_evidence(api, run.repo, run.run_id, run.anchor, message)
    except ApiError as error:
        if error.status != EXISTS or (read_evidence(api, run.repo, run.run_id) or "").strip() != message:
            raise SubmitError(f"the evidence of run {run.run_id} is not on GitHub: {error}") from error


def submit_when_written(run: Run, log: Path, api: Api, last_message: str | None, *,
                        sleep: Callable[[float], None] = time.sleep, wait: float = LOG_WAIT_SECONDS) -> str:
    """``submit`` once the harness has written the log's end, waiting at most *wait* seconds for it."""
    waited = 0.0
    while True:
        try:
            return submit(run, log, api, last_message)
        except LogNotComplete:
            if waited >= wait:
                raise
        sleep(LOG_POLL_SECONDS)
        waited += LOG_POLL_SECONDS


def on_stop(payload: Mapping[str, object], api_for: Callable[[str], Api] = pinned_api,
            sleep: Callable[[float], None] = time.sleep) -> JsonDict:
    """The stop hook's call for a reviewer that ended: what was done, for the hook's log. It never blocks the stop.

    Evidence that was not sent is told on stderr and, as the hook's own answer, in a message the harness shows the user.
    """
    log = Path(str(payload.get("agent_transcript_path") or ""))
    said, run_id = payload.get("last_assistant_message"), ""
    try:
        run_id = run_id_of(log.read_bytes())
        if not run_id:
            raise ValueError(f"{log} is no reviewer's log")
        run = load(run_id)
        submit_when_written(run, log, api_for(run.repo), said if isinstance(said, str) else None, sleep=sleep)
    except Exception as error:  # noqa: BLE001 -- reported: the run stays open and push-ready names the way out
        why = f"{type(error).__name__}: {error}"
        told = f"the evidence of session review {run_id or '(unknown)'} was not sent: {why}"
        if run_id:
            tool = "python3 scripts/session_review.py"
            told += f". Send it with `{tool} submit {run_id}`, or give it up with `{tool} abandon {run_id}`"
        print(told, file=sys.stderr)
        print(json.dumps({"systemMessage": told}))
        return {"why": "session_review", "run": run_id, "submitted": False, "error": why}
    return {"why": "session_review", "run": run_id, "submitted": True}
