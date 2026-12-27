"""Filed reviewer audits: one that is in force clears the MEDIUM-rate WARN of its rung (founders' decision, 2026-11-29).

A rung over the MEDIUM target is a question: does it abuse the grade, or are the other rungs too lax? Somebody who
checked files the answer as a Markdown file in ``check_platform.review_audits.folder``. Its header, the lines up to the
first blank one, is exactly these four, each once and in any order; the findings follow::

    Rung: codex:gpt-6.2-sol
    Audit verdict: NOT ABUSING
    Audited at: 2026-11-29T11:33:11Z
    Valid until: 2026-12-13T11:33:11Z

``review_rung_medium/<rung>`` reads PASS, naming the file and its expiry, only while it is WARN and the audit of THAT
rung in force (``Audited at <= now < Valid until``) concludes :data:`CLEARING`. Of several in force the newest decides,
so a later ``ABUSING`` ends what an earlier audit cleared. Everything else leaves the row as graded: no audit, one not
begun or expired, another rung's, any other verdict. No other row is changed, the HIGH row included.

A file that is no valid audit, one that holds longer than ``valid_days`` included, makes its rung's MEDIUM row UNKNOWN,
whatever its grade, naming the file and the defect. When its rung cannot be read, or has no MEDIUM row in the window,
the row ``review_audits`` says so; without such a file that row is absent. Every ``*.md`` of the folder is read as an
audit, and subfolders are not entered. The files are local: no GitHub call.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

from check_platform.context import Context
from check_platform.review_audits_config import AuditSettings
from check_platform.rows import Row, Status

SECTION = "reviews"
ROW_AUDITS = "review_audits"
CLEARING = frozenset({"NOT ABUSING", "OTHERS TOO LAX"})
VERDICTS = CLEARING | {"ABUSING", "INCONCLUSIVE"}
HEADERS = ("Rung", "Audit verdict", "Audited at", "Valid until")
RUNG_RE = re.compile(r"[a-z0-9_.-]+:[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Audit:
    path: str
    rung: str
    verdict: str
    audited_at: datetime
    valid_until: datetime


@dataclass(frozen=True)
class Defect:
    """A file that is no valid audit; ``rung`` is ``None`` when the file names no single readable one."""

    path: str
    rung: str | None
    reason: str


class MalformedAudit(ValueError):
    """What is wrong with the header of one audit file."""


def _lines(text: str) -> list[tuple[str, str, str]]:
    """The header as ``(line, key, value)``: everything before the first blank line."""
    out = []
    for line in text.split("\n\n", 1)[0].splitlines():
        key, _, value = line.partition(":")
        out.append((line, key, value.strip()))
    return out


def _header(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line, key, value in _lines(text):
        if key not in HEADERS or key in fields:
            raise MalformedAudit(f"header line {line!r} is not one of {', '.join(HEADERS)} (each once)")
        fields[key] = value
    if missing := [key for key in HEADERS if key not in fields]:
        raise MalformedAudit(f"the header lacks {', '.join(missing)}")
    return fields


def _instant(fields: dict[str, str], key: str) -> datetime:
    try:
        at = datetime.fromisoformat(fields[key])
    except ValueError as exc:
        raise MalformedAudit(f"{key} {fields[key]!r} is not an ISO-8601 instant") from exc
    if at.tzinfo is None:
        raise MalformedAudit(f"{key} {fields[key]!r} names no time zone")
    return at


def _named_rung(text: str) -> str | None:
    """The rung a malformed file is about, when its header names exactly one."""
    named = {value for _, key, value in _lines(text) if key == "Rung"}
    rung = named.pop() if len(named) == 1 else ""
    return rung if RUNG_RE.fullmatch(rung) else None


def parse(path: str, text: str, valid_days: int) -> Audit:
    """One audit file; :class:`MalformedAudit` names what is wrong with its header."""
    fields = _header(text)
    rung, verdict = fields["Rung"], fields["Audit verdict"]
    if not RUNG_RE.fullmatch(rung):
        raise MalformedAudit(f"Rung {rung!r} is not <engine>:<model>")
    if verdict not in VERDICTS:
        raise MalformedAudit(f"Audit verdict {verdict!r} is not one of {', '.join(sorted(VERDICTS))}")
    audited_at, valid_until = _instant(fields, "Audited at"), _instant(fields, "Valid until")
    if not timedelta(0) < valid_until - audited_at <= timedelta(days=valid_days):
        raise MalformedAudit(f"Valid until {fields['Valid until']} is not after Audited at {fields['Audited at']} and "
                             f"at most {valid_days} days later")
    return Audit(path, rung, verdict, audited_at, valid_until)


def read(root: Path, settings: AuditSettings) -> tuple[list[Audit], list[Defect]]:
    """Every ``*.md`` in the audit folder of ``root``. Only a missing folder is no audit: one that cannot be listed, or
    a file that cannot be read, is a defect without a rung."""
    audits: list[Audit] = []
    defects: list[Defect] = []
    try:
        names = sorted(file.name for file in (root / settings.folder).iterdir() if file.name.endswith(".md"))
    except FileNotFoundError:
        return audits, defects
    except OSError as exc:
        return audits, [Defect(settings.folder, None, f"the folder cannot be listed ({type(exc).__name__}: {exc})")]
    for path in (f"{settings.folder}/{name}" for name in names):
        text = ""
        try:
            text = (root / path).read_text(encoding="utf-8")
            audits.append(parse(path, text, settings.valid_days))
        except MalformedAudit as exc:
            defects.append(Defect(path, _named_rung(text), str(exc)))
        except (OSError, UnicodeDecodeError) as exc:
            defects.append(Defect(path, None, f"it cannot be read ({type(exc).__name__}: {exc})"))
    return audits, defects


def _in_force(rung: str, audits: Sequence[Audit], now: datetime) -> Audit | None:
    """The newest audit of ``rung`` in force; of two of the same instant, the one that does not clear."""
    held = [audit for audit in audits if audit.rung == rung and audit.audited_at <= now < audit.valid_until]
    return max(held, key=lambda audit: (audit.audited_at, audit.verdict not in CLEARING, audit.path), default=None)


def _unknown(row: Row, defects: Sequence[Defect], settings: AuditSettings) -> Row:
    named = "; ".join(f"audit {defect.path} is malformed: {defect.reason}" for defect in defects)
    return replace(row, status=Status.UNKNOWN, value=f"{row.value}; {named}",
                   evidence=(*row.evidence, *(defect.path for defect in defects)),
                   action=f"repair each named file: its header is exactly the lines {', '.join(HEADERS)}, a verdict "
                   f"of {', '.join(sorted(VERDICTS))}, and instants with a zone, at most {settings.valid_days} days "
                   "apart (docs/check_platform.md, \"Filing a reviewer audit\")")


def _medium_row(ctx: Context, row: Row, rung: str, audits: Sequence[Audit], defects: Sequence[Defect]) -> Row:
    if own := [defect for defect in defects if defect.rung == rung]:
        return _unknown(row, own, ctx.board.review_audits)
    audit = _in_force(rung, audits, ctx.now) if row.status is Status.WARN else None
    if audit is None or audit.verdict not in CLEARING:
        return row
    return replace(row, status=Status.PASS, evidence=(*row.evidence, audit.path), action="",
                   value=f"{row.value}; WARN cleared by audit {audit.path} ({audit.verdict}, audited "
                   f"{ctx.when(audit.audited_at)}, valid until {ctx.when(audit.valid_until)})")


def apply(ctx: Context, rows: Sequence[Row], row_medium: str) -> list[Row]:
    """``rows`` with each ``<row_medium>/<rung>`` read against the filed audits, then ``review_audits`` for the files
    no such row can carry."""
    settings = ctx.board.review_audits
    audits, defects = read(ctx.repo_root, settings)
    rungs = {row.id: row.id.removeprefix(f"{row_medium}/") for row in rows if row.id.startswith(f"{row_medium}/")}
    out = [_medium_row(ctx, row, rungs[row.id], audits, defects) if row.id in rungs else row for row in rows]
    if left := [defect for defect in defects if defect.rung not in rungs.values()]:
        base = Row(ROW_AUDITS, SECTION, Status.NA, f"{len(left)} defect(s) that no MEDIUM row can say",
                   f"every audit in {settings.folder}/ is valid")
        out.append(_unknown(base, left, settings))
    return out
