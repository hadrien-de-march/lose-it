"""Checks 5 to 10, 12 and 13 of a session review: what its log says the reviewer was, read and answered.

Each check returns None, or the reason the evidence is refused. The evidence comes from the session, so every value is
read as untrusted: a missing key or a wrong type is a refusal, never an exception that names nothing. The table of all
checks is in docs/session-review.md.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Mapping

from session_review_brief import BRIEF_FOLDER, REVIEWER_MODEL, Brief, line_count, received_sha256, render_prompt
from session_review_extract import AGENT_TYPE, parse_final

Evidence = Mapping[str, object]
EFFORT = "medium"
#: A row the harness writes itself, with no model behind it.
SYNTHETIC_MODEL = "<synthetic>"
#: What an interactive session writes; a headless one writes `sdk-cli`.
INTERACTIVE = "cli"
#: The bounds of a plausible reading: no text costs fewer tokens than one for this many bytes.
MAX_BYTES_PER_TOKEN = 8
#: Seconds a prompt or answer may be dated before the one above it: the harness writes parallel results late.
TIME_SLACK = 2.0
COUNTS = {"user_prompts": 1, "parent_messages": 0, "compactions": 0, "hook_texts": 0, "instruction_files": 0}


def when(text: object) -> float | None:
    """The epoch seconds of an ISO time as the log writes it, or None."""
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def rows(evidence: Evidence, key: str) -> list[object]:
    value = evidence.get(key)
    return value if isinstance(value, list) else []


def model_rows(evidence: Evidence) -> list[Mapping[str, object]]:
    found = [row for row in rows(evidence, "messages") if isinstance(row, Mapping)]
    return [row for row in found if row.get("model") != SYNTHETIC_MODEL]


def check_prompt(evidence: Evidence, brief: Brief) -> str | None:
    """5. The prompt is the template, word for word."""
    want = render_prompt(str(evidence.get("run_id")), str(evidence.get("repo")), str(evidence.get("head")),
                         BRIEF_FOLDER, brief.sha256)
    return None if evidence.get("prompt") == want else "the prompt is not the fixed one"


def check_agent(evidence: Evidence, _brief: Brief) -> str | None:
    """6. The pinned agent type, launched by an interactive session itself."""
    want = {"agent_type": AGENT_TYPE, "is_fork": False, "spawn_depth": 1, "entrypoint": INTERACTIVE}
    for key, value in want.items():
        seen = evidence.get(key)
        if seen != value or isinstance(seen, bool) != isinstance(value, bool):
            return f"{key} is {seen!r}, not {value!r}"
    return None


def check_model(evidence: Evidence, _brief: Brief) -> str | None:
    """7. Every answer comes from the pinned model at medium effort."""
    answers = model_rows(evidence)
    if not answers:
        return "no answer of a model is in the log"
    for row in answers:
        if row.get("model") != REVIEWER_MODEL or row.get("effort") != EFFORT:
            return f"a row ran on {row.get('model')!r} at effort {row.get('effort')!r}"
    return None


def check_untouched(evidence: Evidence, _brief: Brief) -> str | None:
    """8. One prompt and nothing else reached the reviewer. An unknown attachment kind is sampled, not refused."""
    for key, value in COUNTS.items():
        if evidence.get(key) != value or isinstance(evidence.get(key), bool):
            return f"{key} is {evidence.get(key)!r}, not {value}"
    if not isinstance(evidence.get("unknown_types"), list):
        return "the list of unknown row types is missing"
    unknown = [str(kind) for kind in rows(evidence, "unknown_types") if not str(kind).startswith("attachment:")]
    return f"unknown row types: {', '.join(sorted(unknown))}" if unknown else None


def check_tools(evidence: Evidence, brief: Brief) -> str | None:
    """9. Only Read, only on files of the brief."""
    if evidence.get("other_tools") != []:
        return f"other tools ran: {evidence.get('other_tools')!r}"
    names = set(brief.names)
    reads = rows(evidence, "reads")
    outside = [read for read in reads if not isinstance(read, Mapping) or read.get("file") not in names]
    return f"{len(outside)} read(s) outside the brief" if outside else None


def _number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else -1


def check_received(evidence: Evidence, brief: Brief) -> str | None:
    """10. Every file of the brief was received in full, with the server's own hash for each range."""
    reads = [read for read in rows(evidence, "reads") if isinstance(read, Mapping) and _number(read.get("lines")) != 0]
    for name, content in brief.files:
        total = line_count(content)
        seen: set[int] = set()
        for read in (item for item in reads if item.get("file") == name):
            start, count = _number(read.get("start")), _number(read.get("lines"))
            if start < 1 or count < 1 or start + count - 1 > total:
                return f"{name}: a read names lines the file does not have"
            if read.get("sha256_received") != received_sha256(content, start, count):
                return f"{name}: lines {start} to {start + count - 1} are not the text the server built"
            seen.update(range(start, start + count))
        if len(seen) != total:
            return f"{name}: {total - len(seen)} of {total} lines were never received"
    return None


def _chain_break(links: Sequence[object]) -> str | None:
    """An attachment carries the time it was made, often before the row above it: only its parent is checked."""
    known: set[str] = set()
    last = float("-inf")
    for index, link in enumerate(links):
        if not isinstance(link, list) or len(link) != 4:
            return f"link {index} is malformed"
        uuid, parent, at = str(link[0]), str(link[1]), when(link[3])
        if uuid in known or (parent not in known if index else parent != ""):
            return f"link {index} does not follow an earlier row"
        known.add(uuid)
        if at is None:
            return f"link {index} has no time"
        if str(link[2]).startswith("attachment:"):
            continue
        if at < last - TIME_SLACK:
            return f"link {index} is dated {last - at:.0f} s before a row above it"
        last = max(last, at)
    return None


def _tokens(row: Mapping[str, object], *keys: str) -> int:
    usage = row.get("usage")
    return sum(max(_number(usage.get(key)), 0) for key in keys) if isinstance(usage, Mapping) else 0


def check_chain(evidence: Evidence, brief: Brief) -> str | None:
    """12. The rows follow each other, in time order, and the tokens fit what was read and answered."""
    links = rows(evidence, "links")
    broken = _chain_break(links) if links else "the log has no linked row"
    if broken:
        return broken
    uuids = {str(link[0]) for link in links if isinstance(link, list)}
    if any(str(row.get("uuid")) not in uuids for row in model_rows(evidence)):
        return "an answer is not in the chain of rows"
    size = sum(len(content) for _name, content in brief.files)
    context = max(_tokens(row, "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
                  for row in model_rows(evidence))
    if context < size / MAX_BYTES_PER_TOKEN:
        return f"the largest context was {context} tokens, too few for the {size} bytes of the brief"
    written = sum(_tokens(row, "output_tokens") for row in model_rows(evidence))
    answer = len(str(evidence.get("final_text") or "").encode("utf-8"))
    enough = written >= answer / MAX_BYTES_PER_TOKEN
    return None if enough else f"{written} tokens cannot write an answer of {answer} bytes"


def check_final(evidence: Evidence, _brief: Brief) -> str | None:
    """13. The last text is the reviewer's answer, and it is the verdict used."""
    text = evidence.get("final_text")
    answer = parse_final(text) if isinstance(text, str) else None
    review = answer.get("review") if answer else None
    if not isinstance(review, Mapping) or not isinstance(review.get("findings"), list):
        return "the final text is not the reviewer's JSON answer"
    return None


CHECKS: tuple[tuple[int, Callable[[Evidence, Brief], str | None]], ...] = (
    (5, check_prompt), (6, check_agent), (7, check_model), (8, check_untouched), (9, check_tools),
    (10, check_received), (12, check_chain), (13, check_final),
)


def log_refusal(evidence: Evidence, brief: Brief) -> tuple[int, str] | None:
    """The first check the log fails, as ``(number, reason)``."""
    for number, check in CHECKS:
        reason = check(evidence, brief)
        if reason:
            return number, reason
    return None
