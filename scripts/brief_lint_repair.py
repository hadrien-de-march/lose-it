"""Repair the boilerplate lines of a subagent brief instead of refusing the launch (founders' request, 2026-12-19).

A refused Agent launch throws away the whole generated brief, often thousands of output tokens, and the session writes
it again. The ``Waits:``, ``Handoff:`` and (in a critical brief) ``Changes:`` lines carry no information the session has
to think about: each has one canonical value. So in ``refuse`` mode ``scripts/brief_lint.py --hook`` rewrites them
here, returns the launch ALLOWED with the corrected brief as the PreToolUse ``updatedInput`` (Claude Code's
``hookSpecificOutput``, which replaces the whole tool input), and prints one stderr line naming what it repaired.

Only those lines change: a missing line is appended at the end, a malformed, doubled or over-cap line is replaced in
place by the canonical one (its doubles dropped), and every other byte of the brief is kept. A ``Changes:`` line that
declares ``docs`` or ``none`` is a choice, not wording: it is never rewritten to ``code``, so the lint refuses the
critical brief that carries it, also when a plain ``Changes: code`` stands beside a decorated ``- Changes: none``
(:func:`mixed_changes`). The content lines
(``Task class``, ``Scope``, ``Failure modes``, ``Owns PR``, ``Runbook``) cannot be invented and still refuse.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable

MAX_TURNS = 150
WAITS = "Waits: foreground chunks of at most 150 s on its exit condition; never end the turn while it runs"
HANDOFF = "Handoff: 150 tool calls, PROGRESS.md in {folder}"
CHANGES = "Changes: code"
DEFAULT_FOLDER = "the session scratchpad"
#: The folder an existing ``Handoff:`` names; else the first scratch path the brief mentions.
HANDOFF_FOLDER = re.compile(r".*PROGRESS\.md in (?P<folder>\S.*?)\s*")
SCRATCH_PATH = re.compile(r"(?P<path>/[^\s`'\"<>]*scratch[^\s`'\"<>,;)]*)")
#: A line that declares no code diff, well formed or not: a list mark, quotes, Markdown marks or brackets may stand
#: before the key and around the key, the colon and the word, and "only" before the word. A mention later in a
#: sentence is no declaration.
NOT_CODE = re.compile(
    r"[\W_]*(?:[0-9]+[.)][\W_]*)?Changes(?:[^\w:]|_)*:[\W_]*(?:only[\W_]+)?(?:docs|none)(?![^\W_])",
    re.IGNORECASE)
#: What may follow the word when the whole line is the declaration: "only" (also after a closing mark, as in
#: ``**docs** only``), marks, a remark in brackets or after a colon.
DECLARED_ALONE = re.compile(r"(?:[\W_]+only(?![^\W_]))?(?:[\W_]*|[*_`'\"\s]*[(:].*)", re.IGNORECASE)
Parse = Callable[[str], tuple[dict[str, str], list[str]]]


def mixed_changes(text: str, values: dict[str, str]) -> list[str]:
    """The defect of a critical brief whose parsed ``Changes:`` value is code while another line, which the grammar does
    not read (a list item, bold or quoted), declares ``docs`` or ``none``. A plain second ``Changes:`` line is the
    parser's own duplicate, and a line that goes on as a sentence (``- Changes: none to the schema``) is prose."""
    if values.get("Task class") != "critical" or values.get("Changes", "").split(":", 1)[0] != "code":
        return []
    for line in text.split("\n"):
        found = None if line.startswith("Changes:") else NOT_CODE.match(line)
        if found is not None and DECLARED_ALONE.fullmatch(line[found.end():]):
            return [f"the brief states both `Changes: code` and `{line.strip()[:80]}`; keep the one that is true"]
    return []


def key_rows(lines: list[str], key: str) -> list[int]:
    """The indexes of the lines that state ``key`` (``Key:`` at the start of the line)."""
    return [index for index, raw in enumerate(lines) if raw.rstrip().startswith(f"{key}:")]


def handoff_line(text: str, lines: list[str], rows: list[int]) -> str:
    """The canonical ``Handoff:`` line, keeping the folder the brief already names."""
    for index in rows:
        found = HANDOFF_FOLDER.fullmatch(lines[index].rstrip())
        if found is not None:
            return HANDOFF.format(folder=found.group("folder"))
    scratch = SCRATCH_PATH.search(text)
    return HANDOFF.format(folder=scratch.group("path").rstrip(".") if scratch else DEFAULT_FOLDER)


def needs_repair(key: str, values: dict[str, str], rows: list[int]) -> bool:
    """A boilerplate key is repaired when absent, malformed, doubled, or (Handoff) over the turn cap."""
    if key not in values or len(rows) != 1:
        return True
    return key == "Handoff" and int(values[key].split(" ", 1)[0]) > MAX_TURNS


def rewrite(lines: list[str], rows: list[int], line: str) -> list[str]:
    """``lines`` with the first of ``rows`` replaced by ``line`` and the others dropped; appended when none."""
    if not rows:
        return [*lines, line]
    ending = "\r" if lines[rows[0]].endswith("\r") else ""
    return [line + ending if index == rows[0] else raw for index, raw in enumerate(lines) if index not in rows[1:]]


def repair_brief(text: str, parse: Parse) -> tuple[str, list[str]]:
    """The brief with its boilerplate lines repaired, and the keys repaired (empty: ``text`` is returned unchanged)."""
    values, _ = parse(text)
    keys = ["Handoff", "Waits"] + (["Changes"] if values.get("Task class") == "critical" else [])
    lines, repaired = text.split("\n"), []
    for key in keys:
        rows = key_rows(lines, key)
        if not needs_repair(key, values, rows) or (key == "Changes" and any(map(NOT_CODE.match, lines))):
            continue
        canonical = {"Waits": WAITS, "Changes": CHANGES}.get(key) or handoff_line(text, lines, rows)
        if not rows and lines and lines[-1] == "":
            lines.pop()  # append before the final newline, keeping it
            lines = [*rewrite(lines, rows, canonical), ""]
        else:
            lines = rewrite(lines, rows, canonical)
        repaired.append(key)
    return ("\n".join(lines), repaired) if repaired else (text, [])


def repair_payload(raw: str, parse: Parse) -> tuple[str, dict[str, object], list[str]] | None:
    """(the repaired payload, its full tool input, the keys repaired) of an Agent launch; None when nothing to do."""
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("tool_name") != "Agent":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict) or tool_input.get("subagent_type") == "fork":
        return None
    prompt = tool_input.get("prompt")
    if not isinstance(prompt, str):
        return None
    fixed, repaired = repair_brief(prompt, parse)
    if not repaired:
        return None
    updated: dict[str, object] = {**tool_input, "prompt": fixed}
    return json.dumps({**payload, "tool_input": updated}), updated, repaired


def note(repaired: list[str]) -> str:
    """The one line naming what the hook repaired."""
    lines = ", ".join(f"`{key}:`" for key in repaired)
    return (f"brief_lint: repaired the boilerplate {lines} line(s) of this Agent brief to the canonical wording; "
            "the launch goes on with the corrected brief")
