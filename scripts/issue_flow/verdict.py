"""What an evaluator answers, the evidence it stands on, and the digest that ties a verdict to the issue's text."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Final

from .model import Issue

#: Characters of a quoted text kept in a closing comment; the link carries the rest.
QUOTE_LIMIT: Final = 300
_HTML_COMMENT: Final = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)


class Outcome(str, Enum):
    CLEARED = "cleared"  # the condition cleared: `close --apply` may close the issue
    REPORT = "report"  # it cleared, but another tool closes this kind of issue
    HELD = "held"
    UNREADABLE = "unreadable"  # a fact could not be read; never "cleared" and never "held"


@dataclass(frozen=True)
class Evidence:
    what: str
    text: str
    url: str
    at: datetime


@dataclass(frozen=True)
class Evaluation:
    outcome: Outcome
    reason: str
    #: What the verdict rests on, without any moving part: the same fact read again gives the same key.
    key: str = ""
    evidence: tuple[Evidence, ...] = ()


def held(reason: str) -> Evaluation:
    return Evaluation(Outcome.HELD, reason)


def quoted(text: str) -> str:
    """Someone else's text inside our comment: one line, no HTML comment, no mention, no code span, cut to length."""
    flat = " ".join(_HTML_COMMENT.sub("", text).split()).replace("`", "'").replace("@", "@\u200b")
    return flat[:QUOTE_LIMIT] + ("…" if len(flat) > QUOTE_LIMIT else "")


def issue_digest(issue: Issue) -> str:
    """SHA-256 of the exact title and body a verdict was given on."""
    text = json.dumps([issue.title, issue.body])
    return hashlib.sha256(text.encode("ascii")).hexdigest()
