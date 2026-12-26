"""The evidence of a session review, built from the harness's own log of the reviewer.

Built from an allow-list: ids, counts, hashes, times, names that match a strict pattern, and the reviewer's own final
text. Nothing is copied and then cleaned, so instruction files, mail, keys or links in a log cannot leave the machine.
The final text passes a scan for secrets first. A log that is cut raises; a Read that was cut is recorded as cut.
Python 3.8 and the standard library only. The row kinds are those of Claude Code 2.1.354.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Mapping

from session_review_brief import BRIEF_FOLDER, prompt_fields, render_prompt, sha256_text

SCHEMA = 1
AGENT_TYPE = "session-reviewer"
MAX_EVIDENCE_BYTES = 512 * 1024
Row = Mapping[str, object]

KNOWN_ROWS = frozenset({"user", "assistant", "attachment", "data-flow-records", "api-request-shape", "api-request-blob",
                        "api-request"})
KNOWN_ATTACHMENTS = frozenset(f"attachment:{kind}" for kind in (
    "agent_listing_delta", "credential_org", "critical_system_reminder", "date", "deferred_tools_delta",
    "deferred_tools_record", "environment", "mcp_instructions_delta", "model", "prompt_snapshot",
    "remote_session_change", "session_context", "skill_listing", "total_tokens_reminder"))
INSTRUCTION_KINDS = frozenset({"instructions", "nested_memory", "memory", "relevant_memories", "claude_md"})
PARENT_KINDS = frozenset({"queued_command"})
USAGE = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")

#: Name and shape of what must never be published. The name is all a refusal says.
SECRETS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")),
    ("Anthropic or OpenAI key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("xAI key", re.compile(r"\bxai-[A-Za-z0-9_-]{20,}")),
    ("AWS key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("Google key", re.compile(r"\bAIza[A-Za-z0-9_-]{30,}")),
    ("Slack token", re.compile(r"\bxox[abeoprs]-[A-Za-z0-9-]{10,}")),
    ("Telegram bot token", re.compile(r"\b[0-9]{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("signed web token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("password in a link", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/:@'\"<>{}$]+:[^\s/:@'\"<>{}$]{6,}@")),
)


class LogNotComplete(RuntimeError):
    """The log has no finished answer yet, or a row in it cannot be read."""


class SecretFound(RuntimeError):
    """The reviewer's text holds something shaped like a secret; the message names the shape, never the text."""


@dataclass(frozen=True)
class RunFacts:
    """What ``prepare`` recorded about the run; ``folder`` is the brief's folder on this machine."""

    repo: str
    run_id: str
    head: str
    base: str
    patch_id: str
    body_sha256: str
    brief_sha256: str
    folder: str


def read_rows(log: bytes) -> list[Row]:
    """The log's rows; a cut or unreadable one raises, so a half-written log is never taken for a whole one."""
    if not log.endswith(b"\n"):
        raise LogNotComplete("the log's last row is cut")
    rows: list[Row] = []
    for number, line in enumerate(log.splitlines(), 1):
        try:
            row = json.loads(line)
        except ValueError as error:
            raise LogNotComplete(f"row {number} of the log is not JSON") from error
        if not isinstance(row, dict):
            raise LogNotComplete(f"row {number} of the log is not an object")
        rows.append(row)
    if not rows:
        raise LogNotComplete("the log is empty")
    return rows


def _map(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _word(value: object, pattern: str = r"[A-Za-z0-9_:.<>/ -]{1,100}") -> str:
    """An identifier as it is, ``invalid`` for free text and for anything shaped like a secret."""
    if value is None:
        return ""
    word = str(value)
    secret = any(shape.search(word) for _name, shape in SECRETS)
    return word if re.fullmatch(pattern, word) and not secret else "invalid"


def _id(value: object) -> str:
    return _word(value, r"[A-Za-z0-9_:.<>-]{1,80}")


def _kind_name(value: object) -> str:
    """A name the harness gives a kind of row: plain lower-case words."""
    return _word(value, r"[a-z][a-z_-]{0,39}")


def _version(value: object) -> str:
    return _word(value, r"[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}")


def _whole(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _blocks(row: Row) -> list[Mapping[str, object]]:
    content = _map(row.get("message")).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [_map(block) for block in content] if isinstance(content, list) else []


def _text(row: Row) -> str:
    return "".join(str(block.get("text") or "") for block in _blocks(row) if block.get("type") == "text")


def _kind(row: Row) -> str:
    kind = _kind_name(row.get("type"))
    if kind == "attachment":
        return f"attachment:{_kind_name(_map(row.get('attachment')).get('type'))}"
    return f"system:{_kind_name(row.get('subtype'))}" if kind == "system" else kind


def _is_result(row: Row) -> bool:
    return row.get("type") == "user" and any(block.get("type") == "tool_result" for block in _blocks(row))


def _told(rows: list[Row]) -> dict[str, object]:
    """Counts of everything that spoke to the reviewer beside the harness and the brief."""
    kinds = [_kind(row) for row in rows]
    bare = [kind.partition(":")[2] if kind.startswith("attachment:") else "" for kind in kinds]
    typed = [row for row in rows if row.get("type") == "user" and not _is_result(row)]
    summaries = [row for row in typed if row.get("isCompactSummary")]
    beside = [row for row in rows if _is_result(row) and _text(row)]
    unknown = {kind for kind in kinds if kind not in KNOWN_ROWS and kind not in KNOWN_ATTACHMENTS}
    return {
        "row_types": dict(sorted(Counter(kinds).items())), "unknown_types": sorted(unknown),
        "user_prompts": min(len(typed), 1),
        "parent_messages": max(len(typed) - 1 - len(summaries), 0) + sum(kind in PARENT_KINDS for kind in bare),
        "compactions": max(kinds.count("system:compact_boundary"), len(summaries)),
        "hook_texts": sum(kind.startswith("hook_") for kind in bare) + len(beside),
        "instruction_files": sum(kind in INSTRUCTION_KINDS for kind in bare),
    }


def _message(row: Row) -> dict[str, object]:
    message = _map(row.get("message"))
    usage = _map(message.get("usage"))
    return {"id": _id(message.get("id")), "request_id": _id(row.get("requestId")), "uuid": _id(row.get("uuid")),
            "parent": _id(row.get("parentUuid")), "at": _id(row.get("timestamp")), "model": _id(message.get("model")),
            "effort": _id(row.get("effort")), "usage": {key: _whole(usage.get(key)) for key in USAGE}}


def _tool_calls(rows: list[Row]) -> Iterator[tuple[str, str, Mapping[str, object]]]:
    for row in rows:
        if row.get("type") == "assistant":
            for block in _blocks(row):
                if block.get("type") not in ("text", "thinking", "redacted_thinking"):
                    yield str(block.get("id")), _id(block.get("name") or block.get("type")), _map(block.get("input"))


def _shown_lines(result: Mapping[str, object]) -> tuple[int, list[str], bool]:
    """The first line's number and the lines a Read result shows, ``<number><tab><text>`` counting up by one, and
    whether other text follows them."""
    content = result.get("content")
    if isinstance(content, list):
        content = "".join(str(_map(block).get("text") or "") for block in content)
    start = 0
    shown: list[str] = []
    for line in str(content or "").split("\n"):
        number, tab, text = line.partition("\t")
        if not tab or not number.strip().isdecimal():
            return start, shown, True
        start = start or int(number)
        if int(number) != start + len(shown):
            return start, shown, True
        shown.append(text)
    return start, shown, False


def _read(target: object, result: Mapping[str, object], total: object, folder: str) -> dict[str, object]:
    path = str(target or "")
    name = path[len(folder) + 1:] if path.startswith(f"{folder}/") else ""
    known = re.fullmatch(r"[A-Z]+(?:-[0-9]{2,4})?\.txt", name)
    start, shown, tail = (0, [], True) if result.get("is_error") else _shown_lines(result)
    text = "\n".join(shown).encode("utf-8", "surrogatepass")
    whole = _whole(total)
    return {"file": name if known else "outside", "start": start, "lines": len(shown), "total": whole,
            "cut": tail or start != 1 or len(shown) != whole, "sha256_received": hashlib.sha256(text).hexdigest(),
            "bytes": len(text)}


def _tools(rows: list[Row], folder: str) -> dict[str, object]:
    results = {}
    for row in rows:
        for block in _blocks(row) if _is_result(row) else ():
            if block.get("type") == "tool_result":
                total = _map(_map(row.get("toolUseResult")).get("file")).get("totalLines")
                results[str(block.get("tool_use_id"))] = (block, total)
    reads, others = [], []
    for call, name, given in _tool_calls(rows):
        if name != "Read":
            others.append(name)
            continue
        result, total = results.get(call, ({"is_error": True}, 0))
        reads.append(_read(given.get("file_path"), result, total, folder))
    return {"reads": reads, "other_tools": others}


def _system_prompt(rows: list[Row], agent_file: str) -> dict[str, object]:
    """Whether the pinned instructions were the ones in force, and a hash of the harness's own text around them."""
    texts: dict[str, None] = {}
    for row in rows:
        attachment = _map(row.get("attachment"))
        prompt = attachment.get("systemPrompt")
        if attachment.get("type") == "prompt_snapshot" and isinstance(prompt, list):
            texts["\n\0".join(str(part) for part in prompt)] = None
    body = re.sub(r"\A---\n.*?\n---\n", "", agent_file, count=1, flags=re.DOTALL).strip()
    pinned = bool(texts) and bool(body) and all(body in text for text in texts)
    rest = "\n\0".join(text.replace(body, "", 1) if body else text for text in texts)
    return {"agent_file_sha256": sha256_text(agent_file) if pinned else "",
            "system_prompt_rest_sha256": sha256_text(rest)}


def _last_message(rows: list[Row], message_id: object) -> Iterator[Row]:
    """The rows of the last message, the newest first: up to a user row or another message."""
    for row in reversed(rows):
        if row.get("type") == "user" or row.get("type") == "assistant" and (
                _map(row.get("message")).get("id") != message_id):
            return
        if row.get("type") == "assistant":
            yield row


def _final_text(rows: list[Row]) -> str:
    """The text of the last assistant message, which may span several rows; it must have ended its turn."""
    said = [row for row in rows if row.get("type") == "assistant"]
    if not said:
        raise LogNotComplete("the reviewer has not answered yet")
    last = _map(said[-1].get("message"))
    if last.get("stop_reason") != "end_turn":
        raise LogNotComplete("the reviewer's last message is not the end of its turn")
    if next(row for row in reversed(rows) if row.get("type") in ("assistant", "user")) is not said[-1]:
        raise LogNotComplete("a message to the reviewer has no answer yet")
    text = "".join(reversed([_text(row) for row in _last_message(rows, last.get("id"))]))
    if not text.strip():
        raise LogNotComplete("the reviewer's last message has no text")
    return text


def scan_secrets(text: str) -> None:
    """Raise on anything shaped like a secret, naming the shape only."""
    found = [name for name, pattern in SECRETS if pattern.search(text)]
    if found:
        raise SecretFound(f"the reviewer's answer holds something shaped like a secret ({', '.join(found)})")


def _values(rows: list[Row], key: str, read: Callable[[object], str] = _id) -> str:
    return ",".join(dict.fromkeys(read(row.get(key)) for row in rows if row.get(key) is not None))


def _prompt(rows: list[Row], run: RunFacts) -> dict[str, object]:
    first = next((row for row in rows if row.get("type") == "user"), {})
    prompt = _text(first)
    exact = prompt == render_prompt(run.run_id, run.repo, run.head, run.folder, run.brief_sha256)
    shown = render_prompt(run.run_id, run.repo, run.head, BRIEF_FOLDER, run.brief_sha256) if exact else ""
    return {"prompt": shown, "prompt_sha256": sha256_text(prompt)}


def run_id_of(log: bytes) -> str:
    """The run a log belongs to by its first prompt, empty when that is not a reviewer's prompt.

    A row before it that cannot be read raises ``LogNotComplete``: whose log it is stays unknown.
    """
    for number, line in enumerate(log.splitlines(), 1):
        try:
            row = json.loads(line)
        except ValueError as error:
            raise LogNotComplete(f"row {number} of the log is not JSON") from error
        if not isinstance(row, dict):
            raise LogNotComplete(f"row {number} of the log is not an object")
        if row.get("type") == "user":
            fields = prompt_fields(_text(row))
            return fields.run_id if fields else ""
    return ""


def extract(log: bytes, meta: Mapping[str, object], run: RunFacts, agent_file: str) -> dict[str, object]:
    """The evidence of one finished run, ready for ``evidence_text``."""
    rows = read_rows(log)
    final = _final_text(rows)
    scan_secrets(final)
    kind = _id(meta.get("agentType"))
    return {
        "schema": SCHEMA, "repo": run.repo, "run_id": run.run_id, "head": run.head, "base": run.base,
        "patch_id": run.patch_id, "body_sha256": run.body_sha256, "brief_sha256": run.brief_sha256,
        **_prompt(rows, run), **_system_prompt(rows, agent_file),
        "cli_version": _values(rows, "version", _version), "entrypoint": _values(rows, "entrypoint", _kind_name),
        "agent_type": kind, "is_fork": kind == "fork" or bool(meta.get("isFork")),
        "spawn_depth": _whole(meta.get("spawnDepth")),
        "session_id": _values(rows, "sessionId"), "agent_id": _values(rows, "agentId"),
        **_told(rows), **_tools(rows, run.folder),
        "messages": [_message(row) for row in rows if row.get("type") == "assistant"],
        "links": [[_id(row.get("uuid")), _id(row.get("parentUuid")), _kind(row), _id(row.get("timestamp"))]
                  for row in rows if row.get("uuid")],
        "log_sha256": hashlib.sha256(log).hexdigest(), "log_bytes": len(log), "final_text": final,
    }


def evidence_text(evidence: Mapping[str, object]) -> str:
    """The evidence as the tag's message."""
    text = json.dumps(evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if len(text) > MAX_EVIDENCE_BYTES:
        raise ValueError(f"the evidence is {len(text)} bytes, over {MAX_EVIDENCE_BYTES}")
    return text


def parse_final(final_text: str) -> dict[str, object] | None:
    """The reviewer's answer when it is one JSON object, bare or in one code fence; None for anything else."""
    text = final_text.strip()
    fenced = re.fullmatch(r"```(?:json)?\n(.*)\n```", text, re.DOTALL)
    try:
        answer = json.loads(fenced[1] if fenced else text)
    except ValueError:
        return None
    return answer if isinstance(answer, dict) else None
