#!/usr/bin/env python3
"""In-tree half of ``find_existing_ruling.py``: markers, scoring, tracked-file scan.

Split out of the CLI (agent-review MEDIUM on PR #8698) so no module in this tool
sits at or over the 400-physical-line cap. The split is by RESPONSIBILITY, not
by line count: this module knows how a ruling looks in TEXT and nothing about
``gh``; ``ruling_search_github.py`` knows the GitHub surface; the CLI knows how
to print.

The loud-failure property is enforced here, not decorated: ``_run`` raises on any
non-zero exit, and a tracked file that cannot be READ is recorded as a per-path
FAILURE rather than skipped — a silently unread file is indistinguishable from a
file with no ruling in it, which is the exact inference this tool exists to stop.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

# The marker set is DERIVED from the tree, not guessed: it is the union of the
# spellings a case-insensitive sweep of every tracked ``.py``/``.md``/``.ts``/
# ``.sh``/``.yml`` file actually produces (measured 2026-09-09 — "operator
# ruling" 1296, "operator decision" 895, "operator directive" 310,
# "operator-approved" 137, "operator override" 66, "operator ruled" 54, plus the
# underscore/hyphen variants). One regex covers every separator so a new
# spelling of the same phrase cannot slip past on punctuation alone.
#
# ``USER DECISION REQUIRED`` is in the set for a different reason: it is the
# repo's marker for a question PUT to the operator. A pending one means someone
# is already asking, and an answered one is where the ruling text lives in a PR
# thread. Both are exactly what a session about to prompt needs to see.
#
# ``DECIDED:`` is the fleet's canonical SETTLEMENT sentinel (hstack#943): a PR
# comment whose body starts with it resolves the latest ``USER DECISION
# REQUIRED:`` marker, and every interactively answered prompt is recorded as
# one. It is matched CASE-SENSITIVELY and only at the start of a line, exactly
# as the SessionStart hook and the daemon classifier read it — a lowercase
# "we decided: ..." in prose is not a ruling and must not score as one.
MARKER_PATTERN = re.compile(
    r"operator[\s_\-]*"
    r"(?:ruling|rulings|directive|decision|decisions|ruled|says|answer|"
    r"approved|approval|confirmed|override)"
    r"|user[\s_\-]*decision[\s_\-]*required"
    r"|(?-i:^\s*DECIDED:)",
    re.IGNORECASE,
)

DATE_PATTERN = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")

# Terms carrying no discriminating power. A topic reduced to only these would
# match every ruling in the tree, which is the same as matching none.
STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "should",
        "would",
        "does",
        "not",
        "how",
        "why",
        "what",
        "per",
        "its",
        "are",
        "was",
        "has",
        "have",
        "can",
        "any",
        "all",
        "one",
        "two",
    }
)

TEXT_SUFFIXES = frozenset(
    {".py", ".md", ".ts", ".tsx", ".js", ".sh", ".yml", ".yaml", ".sql", ".toml", ".txt", ".json"}
)

CONTEXT_BEFORE = 2
CONTEXT_AFTER = 4


class RulingSearchError(RuntimeError):
    """A surface could not be searched. Never swallowed, never downgraded."""


class UnreadableFileError(RulingSearchError):
    """ONE tracked file could not be read.

    Its own class because its handling differs: the scan CONTINUES past it and
    keeps every hit found before and after, while the path is recorded in the
    report's ``failures`` so the run still exits non-zero and never claims to
    have searched it.
    """


@dataclass(frozen=True)
class Hit:
    """One place a ruling marker was found, with enough context to judge it."""

    source: str
    location: str
    date: str | None
    score: int
    text: str


@dataclass
class SearchReport:
    """What ran, what was found, and — just as load-bearing — what did not run."""

    hits: list[Hit] = field(default_factory=list)
    searched: list[str] = field(default_factory=list)
    not_searched: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


def topic_terms(topic: str) -> list[str]:
    """The discriminating lowercase words of a free-text topic."""
    raw = [word.lower() for word in re.split(r"[^A-Za-z0-9_]+", topic) if word]
    return [word for word in raw if len(word) >= 3 and word not in STOPWORDS]


def _window(lines: list[str], index: int) -> str:
    start = max(0, index - CONTEXT_BEFORE)
    end = min(len(lines), index + CONTEXT_AFTER + 1)
    return "\n".join(lines[start:end])


def score_window(window: str, terms: list[str], symbol: str | None, scoped_file: bool,
                 marker_line: str = "") -> int:
    """How strongly this marker's context answers the caller's question.

    Zero means "unrelated" and the hit is dropped. Two weights matter. A term on
    the MARKER LINE ITSELF counts double: "the ruling sentence is about your
    topic" is a far stronger signal than "your word appears somewhere in the
    surrounding paragraph", and without it a 4,000-character MPP prompt that
    happens to contain every common word outranks the actual ruling. A
    ``--file``/``--symbol`` scope is worth more still, because it names the exact
    object the caller is about to ask about.
    """
    lowered = window.lower()
    on_marker = marker_line.lower()
    score = sum(1 for term in set(terms) if term in lowered)
    score += sum(1 for term in set(terms) if term in on_marker)
    if symbol is not None and symbol.lower() in lowered:
        score += 3
    if scoped_file:
        score += 3
    return score


def read_text(path: Path) -> str | None:
    """File contents, or ``None`` for a binary/undecodable file.

    ``None`` is not a swallowed error: the caller records the skip in the
    report's ``not_searched`` list, so the run never claims to have read it. A
    file that exists in the index but cannot be OPENED (deleted from the working
    tree, permission denied, a dangling symlink) is a different thing entirely
    and raises :class:`UnreadableFileError` — it is a file this run FAILED to
    search, not one it chose not to.
    """
    if path.suffix.lower() not in TEXT_SUFFIXES:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None
    except OSError as exc:
        raise UnreadableFileError(f"could not read tracked file {path}: {exc}") from exc


def marker_date(lines: list[str], index: int) -> str | None:
    """The date of the ruling on ``lines[index]``: its OWN line first, then the
    nearest context line that is not itself another ruling.

    The first date anywhere in the context window was wrong in a specific way:
    two consecutive rulings ``DECIDED: A (2026-09-01)`` / ``DECIDED: B
    (2026-09-20)`` both read as September 1, which answers "which is newer?"
    backwards. A neighbouring marker line carries ITS ruling's date, so it is
    never borrowed; among the rest the closest line wins, the earlier one at
    equal distance (a heading or date line usually precedes the ruling).
    """
    own = DATE_PATTERN.search(lines[index])
    if own:
        return own.group(1)
    start = max(0, index - CONTEXT_BEFORE)
    end = min(len(lines), index + CONTEXT_AFTER + 1)
    neighbours = sorted(
        (other for other in range(start, end) if other != index),
        key=lambda other: (abs(other - index), other > index),
    )
    for other in neighbours:
        if MARKER_PATTERN.search(lines[other]):
            continue
        found = DATE_PATTERN.search(lines[other])
        if found:
            return found.group(1)
    return None


def scan_text(source: str, location: str, text: str, terms: list[str], symbol: str | None,
              scoped_file: bool) -> list[Hit]:
    """Every ruling marker in one blob of text that is relevant to the topic."""
    lines = text.split("\n")
    hits: list[Hit] = []
    for index, line in enumerate(lines):
        if not MARKER_PATTERN.search(line):
            continue
        window = _window(lines, index)
        score = score_window(window, terms, symbol, scoped_file, marker_line=line)
        if score <= 0:
            continue
        hits.append(
            Hit(
                source=source,
                location=f"{location}:{index + 1}",
                date=marker_date(lines, index),
                score=score,
                text=window.strip(),
            )
        )
    return hits


def _run(args: list[str], cwd: Path) -> str:
    """One subprocess, raising on ANY non-zero exit. No fallback, no `|| true`."""
    try:
        proc = subprocess.run(args, capture_output=True, text=True, check=False, cwd=cwd)
    except OSError as exc:
        # Not a swallow: the failure is re-raised as this module's own loud
        # error so it lands in the FAILED block and exits non-zero, instead of
        # reaching the caller as a raw traceback (a missing --repo-root does
        # exactly this).
        raise RulingSearchError(f"could not run `{' '.join(args)}` in {cwd}: {exc}") from exc
    if proc.returncode != 0:
        raise RulingSearchError(
            f"`{' '.join(args)}` exited {proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '').strip()}"
        )
    return proc.stdout


def tracked_files(repo_root: Path) -> list[str]:
    """Every git-tracked path. A git failure raises — it never reads as 'no files'."""
    # NUL-delimited: git QUOTES a path holding a non-ASCII byte by default
    # (``docs/décisions.md`` prints as ``"docs/d\303\251cisions.md"``), and a
    # quoted name fails the suffix allowlist and is skipped as "non-text".
    return [path for path in _run(["git", "ls-files", "-z"], repo_root).split("\0") if path]


def _is_doc(path: str) -> bool:
    return path.endswith(".md")


def _record_tree_bounds(report: SearchReport, total: int, skipped: int, unreadable: int) -> None:
    """State what the tree scan covered AND what it could not cover."""
    report.searched.append(
        f"in-tree: {total - skipped - unreadable} tracked text files "
        f"(code + CLAUDE.md + AGENTS.md + docs/**.md), markers {MARKER_PATTERN.pattern!r}"
    )
    if skipped:
        report.not_searched.append(
            f"in-tree: {skipped} tracked files skipped as binary/non-text "
            "(suffix outside the text allowlist, or undecodable UTF-8)"
        )
    if unreadable:
        report.not_searched.append(
            f"in-tree: {unreadable} tracked text file(s) could NOT be read — each is named "
            "under FAILED. This run makes NO claim about their contents."
        )


def search_tree(repo_root: Path, terms: list[str], symbol: str | None, scoped: str | None,
                report: SearchReport) -> None:
    """Scan every tracked file for ruling markers, code and docs alike."""
    paths = tracked_files(repo_root)
    skipped = 0
    unreadable = 0
    for rel in paths:
        try:
            text = read_text(repo_root / rel)
        except UnreadableFileError as exc:
            # Per-path, so ONE unreadable file cannot abort the scan and lose
            # every hit already collected — but it is a FAILURE, so the run
            # still exits non-zero and says which path went unsearched.
            unreadable += 1
            report.failures.append(f"in-tree: {exc}")
            continue
        if text is None:
            skipped += 1
            continue
        source = "docs" if _is_doc(rel) else "code"
        scoped_file = scoped is not None and (rel == scoped or rel.endswith("/" + scoped))
        report.hits.extend(scan_text(source, rel, text, terms, symbol, scoped_file))
    _record_tree_bounds(report, len(paths), skipped, unreadable)
