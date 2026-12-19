"""The ``needs:`` graph of one workflow file, read without a YAML library.

The janitor may only ever re-run ONE EXACT JOB (CLAUDE.md "Git Workflow":
``gh run rerun --job <job-database-id>``, never ``--failed``, never a
whole-workflow rerun). GitHub re-runs the selected job AND every job that
depends on it, so which single job restarts every non-successful job of a run
is a question about the ``needs:`` graph — and the Actions jobs API carries no
dependency information at all. This module reads that graph from the workflow
text the run executed; ``ci_janitor_rerun_plan`` answers the question.

A PARSER THAT REFUSES, NOT ONE THAT GUESSES. The janitor host runs an isolated
interpreter with no guarantee PyYAML is present, so this reads the few YAML
shapes a ``jobs:`` mapping legitimately uses (bare or quoted keys at any
consistent indent; ``needs:`` as a scalar, a flow list or a block list;
``name:``; ``strategy:``/``uses:``). Anything else — a flow-mapping ``jobs``,
an anchor or alias, a ``needs`` naming no declared job, a dynamic ``name`` —
raises ``GraphError``, and the caller reruns nothing. A wrong graph would
restart the wrong jobs; no graph restarts none, loudly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_JOBS_HEADER = re.compile(r"jobs:[ \t]*(?:#.*)?")
_KEY = re.compile(r"(?:\"([^\"]+)\"|'([^']+)'|([A-Za-z_][A-Za-z0-9_-]*)):(?:[ \t]+(.*))?$")
_JOB_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


class GraphError(ValueError):
    """The workflow's job graph cannot be read with certainty."""


@dataclass(frozen=True)
class Job:
    """One declared job: its key, the name the jobs API reports, its needs.

    ``display`` is ``None`` when the name is computed (``${{ … }}``) and so
    cannot be matched to an API row. ``fans_out`` is true for a matrix or a
    reusable-workflow call: the API reports several rows for one key, so the
    key names no single job id.
    """

    key: str
    display: str | None
    needs: tuple[str, ...]
    fans_out: bool


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _content(lines: list[str], start: int, end: int) -> list[int]:
    """Indexes of the non-blank, non-comment lines in ``[start, end)``."""
    return [
        index for index in range(start, end)
        if lines[index].strip() and not lines[index].strip().startswith("#")
    ]


def _scalar(raw: str) -> str:
    value = re.sub(r"[ \t]+#.*$", "", raw).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    if value[:1] in {"&", "*", "!", "|", ">", "{", "["}:
        raise GraphError(f"unsupported YAML value {raw!r}")
    return value


def _jobs_block(lines: list[str]) -> tuple[int, int]:
    """``(first, end)`` line indexes of the body under the top-level ``jobs:``."""
    headers = [index for index, line in enumerate(lines) if _JOBS_HEADER.fullmatch(line)]
    if len(headers) != 1:
        raise GraphError(f"expected exactly one top-level `jobs:` mapping, found {len(headers)}")
    end = len(lines)
    for index in range(headers[0] + 1, len(lines)):
        line = lines[index]
        if line.strip() and not line.strip().startswith("#") and not line[0].isspace():
            end = index
            break
    return headers[0] + 1, end


def _job_starts(lines: list[str], first: int, end: int) -> list[tuple[int, str]]:
    content = _content(lines, first, end)
    if not content:
        raise GraphError("the `jobs:` mapping declares no job")
    indent = _indent(lines[content[0]])
    starts: list[tuple[int, str]] = []
    for index in content:
        if _indent(lines[index]) != indent:
            continue
        match = _KEY.match(lines[index][indent:])
        if match is None or re.sub(r"^#.*$", "", (match.group(4) or "").strip()):
            raise GraphError(f"line {index + 1} is not a job key: {lines[index].strip()!r}")
        starts.append((index, match.group(1) or match.group(2) or match.group(3)))
    return starts


def _block_list(lines: list[str], after: int, end: int, parent: int) -> list[str]:
    """The ``- item`` entries under a key whose value continues on later lines.

    Items may sit DEEPER than the key or at the key's OWN indent — YAML's
    compact sequence, ``needs:`` / ``- a`` (agent-review HIGH: stopping at the
    key's indent read that form as "no needs" and silently dropped the edge).
    The list ends at the first line shallower than the key, or at the key's
    indent when that line is not an item. A deeper line that is not an item,
    or a ``needs:`` with no item at all, is refused: a dropped edge is a guess.
    """
    items: list[str] = []
    for index in _content(lines, after + 1, end):
        indent, stripped = _indent(lines[index]), lines[index].strip()
        if indent < parent or (indent == parent and not stripped.startswith("- ")):
            break
        if not stripped.startswith("- "):
            raise GraphError(f"line {index + 1}: `needs:` entry is not a list item")
        items.append(_scalar(stripped[2:]))
    if not items:
        raise GraphError(f"line {after + 1}: `needs:` has no value and no list item under it")
    return items


def _needs(raw: str, lines: list[str], index: int, end: int, parent: int) -> tuple[str, ...]:
    value = re.sub(r"[ \t]+#.*$", "", raw).strip()
    if not value:
        items = _block_list(lines, index, end, parent)
    elif value.startswith("[") and value.endswith("]"):
        items = [_scalar(part) for part in value[1:-1].split(",") if part.strip()]
    else:
        items = [_scalar(value)]
    for item in items:
        if not _JOB_ID.fullmatch(item):
            raise GraphError(f"line {index + 1}: `needs:` names {item!r}, which is not a job id")
    return tuple(items)


def _parse_job(lines: list[str], key: str, start: int, end: int) -> Job:
    body = _content(lines, start + 1, end)
    if not body:
        raise GraphError(f"job {key!r} has an empty body")
    indent = _indent(lines[body[0]])
    display: str | None = key
    needs: tuple[str, ...] = ()
    fans_out = False
    for index in body:
        if _indent(lines[index]) != indent:
            continue
        match = _KEY.match(lines[index][indent:])
        if match is None:
            # A compact sequence item belongs to the key above it; anything
            # else at the property level (``needs : a``, a stray scalar) is a
            # line this reader cannot account for, and a skipped line could be
            # the edge that decides what a rerun restarts.
            if lines[index].strip().startswith("- "):
                continue
            raise GraphError(f"line {index + 1} of job {key!r} is not a property: {lines[index].strip()!r}")
        prop, raw = match.group(3) or match.group(1) or match.group(2), match.group(4) or ""
        if prop == "name":
            name = _scalar(raw)
            display = None if "${{" in name else name
        elif prop == "needs":
            needs = _needs(raw, lines, index, end, indent)
        elif prop in {"strategy", "uses"}:
            fans_out = True
    return Job(key=key, display=display, needs=needs, fans_out=fans_out)


def parse(text: str) -> dict[str, Job]:
    """Every declared job keyed by its id. Raises ``GraphError`` on any doubt."""
    lines = text.splitlines()
    first, end = _jobs_block(lines)
    starts = _job_starts(lines, first, end)
    jobs: dict[str, Job] = {}
    for position, (start, key) in enumerate(starts):
        stop = starts[position + 1][0] if position + 1 < len(starts) else end
        if key in jobs:
            raise GraphError(f"job {key!r} is declared twice")
        jobs[key] = _parse_job(lines, key, start, stop)
    for job in jobs.values():
        unknown = [need for need in job.needs if need not in jobs]
        if unknown:
            raise GraphError(f"job {job.key!r} needs undeclared job(s) {unknown}")
    return jobs


def dependents(jobs: dict[str, Job], root: str) -> set[str]:
    """``root`` plus every job that transitively needs it — what one rerun restarts."""
    closure = {root}
    changed = True
    while changed:
        changed = False
        for job in jobs.values():
            if job.key not in closure and closure.intersection(job.needs):
                closure.add(job.key)
                changed = True
    return closure
