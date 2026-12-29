"""What a reviewer said, read from its log: every answer it ended a turn with, not only the last one.

A finding is counted by the review job's own functions, and an earlier finding that the reviewer does not call
resolved still stands. Texts are compared as findings, because the harness wraps a reviewer's answer in words of its
own when it hands it to the session.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from session_review_answer import RESOLVED, SEVERE, answered, as_verdict, opinion_in
from session_review_audit_logs import ReviewerLog
from session_review_extract import (
    LogNotComplete,
    RunFacts,
    SecretFound,
    evidence_text,
    extract,
    parse_final,
)

HIGH, MEDIUM, EARLIER = "HIGH", "MEDIUM", "EARLIER"
#: Findings by severity and file, so that three HIGH of one file are more than one.
Found = Counter[tuple[str, str]]


@dataclass(frozen=True)
class Said:
    """One answer that ended a turn. ``at`` is None when its row holds no time."""

    text: str
    at: float | None

    @property
    def found(self) -> Found:
        """Its findings."""
        return tally(self.text)

    @property
    def whole(self) -> bool:
        """Whether it holds an answer that a submission could have sent."""
        return opinion_in(self.text) is not None


@dataclass(frozen=True)
class Heard:
    """One reviewer's whole log. ``finished``: its last word is an answer. ``messages``: what the reviewer was told
    after its first prompt, by anything but its own tools."""

    log: ReviewerLog
    began: float | None = None
    answers: tuple[Said, ...] = ()
    finished: bool = False
    messages: int = 0


def seconds(text: object) -> float | None:
    """A log's time; None when it is none, which accuses nobody."""
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _objects(value: object) -> list[Mapping[str, object]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def tally(text: str) -> Found:
    """The findings of an answer that would stop a merge, as the review job counts them. A text without a readable
    answer has none; ``hinted`` says what it names."""
    answer = opinion_in(text)
    if answer is None:
        return Counter()
    level = {**dict.fromkeys(SEVERE, HIGH), MEDIUM: MEDIUM}
    items = _objects(as_verdict(answer, ())["findings"])
    found = Counter((level[str(item["severity"])], str(item.get("file") or "")) for item in items
                    if item["severity"] in level)
    found.update({(EARLIER, str(item.get("id"))) for item in answered(answer, "earlier")
                  if str(item.get("state")).strip().lower() != RESOLVED})
    return found


def hinted(text: str) -> Found:
    """The severities named in a text that holds no whole answer: one that was cut while it was handed over, or one in
    the reviewer's own words. It raises doubt and accuses nobody, because a review may quote a severity."""
    if opinion_in(text) is not None or parse_final(text) is not None:
        return Counter()
    return Counter((HIGH if word in SEVERE else word, "") for word in
                   re.findall(r'"severity"\s*:\s*"(HIGH|DESIGN_CONFLICT|MEDIUM)"', text))


def worst(tallies: Iterable[Found]) -> Found:
    """Everything any of them found."""
    union: Found = Counter()
    for one in tallies:
        union |= one
    return union


def count(found: Found, severity: str) -> int:
    """How many findings of one severity."""
    return sum(number for (kind, _path), number in found.items() if kind == severity)


def beyond(found: Found, known: Found) -> Found:
    """What *found* has and *known* has not. A finding without a file is compared by its number alone."""
    more = {key: number - (known[key] if key[1] else count(known, key[0])) for key, number in found.items()}
    return Counter({key: number for key, number in more.items() if number > 0})


def named(found: Found) -> str:
    """Findings in a few words, without a file's name or the reviewer's text."""
    said = [f"{count(found, kind)} {word}" for kind, word in
            ((HIGH, "HIGH"), (MEDIUM, "MEDIUM"), (EARLIER, "earlier one(s) still open")) if count(found, kind)]
    return " and ".join(said)


def _rows(content: bytes) -> list[Mapping[str, object]]:
    """The rows that can be read; the last one may be half written."""
    rows: list[Mapping[str, object]] = []
    for line in content.splitlines():
        try:
            row = json.loads(line)
        except ValueError:  # why: a cut log is unfinished, and it is judged as that
            continue
        rows += [row] if isinstance(row, dict) else []
    return rows


def _content(row: Mapping[str, object]) -> list[Mapping[str, object]]:
    message = row.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    return [{"type": "text", "text": content}] if isinstance(content, str) else _objects(content)


def _said(row: Mapping[str, object]) -> str:
    return "".join(str(block.get("text") or "") for block in _content(row) if block.get("type") == "text")


def _told(row: Mapping[str, object]) -> bool:
    """Whether the row speaks to the reviewer: a prompt or a message, not the result of its own tool."""
    attachment = row.get("attachment")
    if isinstance(attachment, Mapping) and attachment.get("type") == "queued_command":
        return True
    results = any(block.get("type") == "tool_result" for block in _content(row))
    return row.get("type") == "user" and not results


def _ended(rows: list[Mapping[str, object]]) -> tuple[Said, ...]:
    """Every message that ended a turn; its text may span several rows."""
    texts: dict[str, str] = {}
    ended: dict[str, float | None] = {}
    for row in rows:
        message = row.get("message")
        if row.get("type") == "assistant" and isinstance(message, Mapping):
            key = str(message.get("id"))
            texts[key] = texts.get(key, "") + _said(row)
            if message.get("stop_reason") == "end_turn":
                ended[key] = seconds(row.get("timestamp"))
    return tuple(Said(texts[key], at) for key, at in ended.items() if texts[key].strip())


def answers_in(content: bytes) -> tuple[Said, ...]:
    """Every answer in a copy of a log."""
    return _ended(_rows(content))


def heard(log: ReviewerLog) -> Heard:
    """What the reviewer of this log said, finished or not."""
    rows = _rows(log.content())
    spoken = [row for row in rows if row.get("type") in ("user", "assistant")]
    message = spoken[-1].get("message") if spoken else None
    finished = isinstance(message, Mapping) and message.get("stop_reason") == "end_turn"
    first = next((at for row in rows if (at := seconds(row.get("timestamp"))) is not None), None)
    return Heard(log, first, _ended(rows), finished, max(sum(map(_told, rows)) - 1, 0))


def facts(log: ReviewerLog, published: Mapping[str, object]) -> RunFacts:
    """The run's facts for a rebuild: the folder is the log's, the rest is checked against the start apart."""
    given = {key: str(published.get(key) or "") for key in
             ("repo", "run_id", "head", "base", "patch_id", "body_sha256", "brief_sha256")}
    return RunFacts(folder=log.folder, **given)


def sendable(log: ReviewerLog) -> bool:
    """Whether a submission could have sent this log: a secret in the answer, an answer still to come or a size over
    the limit stops an honest one."""
    try:
        evidence_text(extract(log.content(), log.meta, facts(log, {}), ""))
    except (LogNotComplete, SecretFound, ValueError):  # why: each is a reason not to send, which is the answer
        return False
    return True


def without_answer(content: bytes) -> tuple[bytes, str]:
    """The log with its last answer blanked, and that answer: a text shaped like a secret stops the extractor."""
    rows = [json.loads(line) for line in content.splitlines()]
    last = next(row["message"]["id"] for row in reversed(rows) if row.get("type") == "assistant")
    text = ""
    for row in rows:
        if row.get("type") == "assistant" and row["message"].get("id") == last:
            text += _said(row)
            row["message"]["content"] = [{**block, "text": "x"} if block.get("type") == "text" else block
                                         for block in _content(row)]
    return "".join(json.dumps(row) + "\n" for row in rows).encode("utf-8", "surrogatepass"), text
