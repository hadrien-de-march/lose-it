"""Refuse conversational and private residue on the lines a change adds to source text.

``regrowth.py`` calls :func:`run` wherever the size check runs: in the ``quality`` job and before a push. The kinds of
residue are in ``source_hygiene_patterns.py``, the reading of a file in ``source_hygiene_text.py``, the settings under
``quality.source_hygiene`` (``regrowth_config.py``). ``check_source_hygiene.py`` counts the whole tree.

Only what the change adds is judged. A line that moved is not new, and neither is a phrase that stood in the same file
before, however its lines are wrapped now.

One line passes with ``hygiene-allow: <why it must stay>`` on it, or alone in a comment on the line above; above the
first line of a text that goes over several lines, it covers that whole text. The report counts what passed so.
"""

from __future__ import annotations

import re
import sys
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap import is_exempt_path, is_test_path  # noqa: E402
from regrowth_changes import Change  # noqa: E402
from regrowth_config import DEFAULT_SUFFIXES, SourceHygienePolicy  # noqa: E402
from source_hygiene_patterns import CATEGORIES  # noqa: E402
from source_hygiene_text import (  # noqa: E402
    CODE,
    COMMENT,
    DOC_SUFFIXES,
    DOCSTRING,
    MARKUP_SUFFIXES,
    STRING,
    Block,
    blocks,
    has_language,
    one_line_end,
    suffix,
    text_starts,
)

ALLOW = re.compile(r"\bhygiene-allow: *(\S.{9,})")
#: What may stand before a marker that covers the text below it: nothing, or what opens a comment.
ALONE = re.compile(r"\s*(?:#+:?|//+|--|\{?/?\*+|<!--|\{#-?|\.\.)?\s*")
#: What was said and measured at the time is the content of these; ``quality.source_hygiene.exempt_paths`` adds to them.
RECORDS = ("changelog.d/", "docs/dispositions/", "docs/retros/", "docs/audits/", "docs/plans/", "docs/reports/",
           "docs/research/", "docs/implementation_plans/", "docs/ci_optimization_audit")
#: Of documents only: ``license_check.py`` is code like any other. A pull request template is a form to fill in.
RECORD_NAMES = re.compile(r"CHANGELOG|LICEN[CS]E|NOTICE|COPYING|AUTHORS|CONTRIBUTORS|PULL_REQUEST_TEMPLATE",
                          re.IGNORECASE)
#: ``hstack sync`` writes the checkout path of the machine into these on purpose, and keeps them out of its ledger.
MACHINE_FILES = ("shell/hstack.zsh", "agent-orchestrator.yaml")
THIRD_PARTY = ("third_party", "third-party", "vendor", "vendored")
#: ``.partial`` is a piece of a workflow or a hook template, with their ``#`` comments.
JUDGED_SUFFIXES = ("", ".partial", *DEFAULT_SUFFIXES, *DOC_SUFFIXES, *MARKUP_SUFFIXES)
CONTEXT = 30
#: Fewer words between quotes are a key, a label or an entry of a word list, not a sentence.
SENTENCE_WORDS = 5


class Hit(NamedTuple):
    """One piece of residue: where, which kind, the words, and the words around it."""

    path: str
    lines: tuple[int, ...]
    category: str
    words: str
    around: str
    excused: bool = False


class Reading(NamedTuple):
    """The residue of one file, and why Python had to be read line by line."""

    hits: list[Hit]
    unparsed: str | None = None


def is_record(path: str) -> bool:
    """A record of the past, a legal notice, a form or somebody else's work: its words are its content."""
    parts = PurePosixPath(path).parts
    written = suffix(path) in ("", *DOC_SUFFIXES) and any(RECORD_NAMES.search(part) for part in parts)
    return written or path.startswith(RECORDS) or not set(THIRD_PARTY).isdisjoint(parts)


def left_out(path: str, policy: SourceHygienePolicy) -> bool:
    """Whether this path is left out on purpose, whatever its language."""
    return is_record(path) or path in MACHINE_FILES or is_exempt_path(path, policy.exempt_paths)


def judged(path: str, policy: SourceHygienePolicy) -> bool:
    """Whether the check reads this path."""
    return policy.enabled and suffix(path) in JUDGED_SUFFIXES and not left_out(path, policy)


def is_test(path: str) -> bool:
    """A test file: its strings are inputs, so only its comments and docstrings are read."""
    name = PurePosixPath(path).name
    return is_test_path(path) or ".test." in name or ".spec." in name or "__tests__" in PurePosixPath(path).parts


def _found(path: str, block: Block, wanted: Iterable[str]) -> Iterator[Hit]:
    """The hits of one block, its lines joined by a space."""
    text, starts = "", []
    for number, line in block.lines:
        starts.append((len(text), number))
        text += line.strip() + " "
    label = block.part == STRING and len(text.split()) < SENTENCE_WORDS
    for name in wanted:
        if not CATEGORIES[name].hint.search(text):
            continue
        end = 0
        rules = [rule.pattern for rule in CATEGORIES[name].rules
                 if block.part in rule.parts and (CODE in rule.parts or not label)]
        for match in sorted((match for rule in rules for match in rule.finditer(text)), key=re.Match.start):
            if match.start() < end:  # two rules of one kind on the same words
                continue
            end = match.end()
            first = max(at for at, _ in starts if at <= match.start())
            lines = tuple(number for at, number in starts if first <= at < end)
            yield Hit(path, lines, name, match.group(0), text[max(0, match.start() - CONTEXT):end + CONTEXT])


def _once(hits: Iterable[Hit]) -> list[Hit]:
    """Each piece of residue once: the line of a comment or a string is also read as code."""
    found: dict[tuple[str, int, str], Hit] = {}
    for hit in hits:
        found.setdefault((hit.category, hit.lines[0], hit.words.strip()), hit)
    return list(found.values())


def _marked(path: str, text: str, hits: list[Hit]) -> list[Hit]:
    """The same hits, those a marker covers named as excused."""
    if not ALLOW.search(text):
        return hits
    starts = text_starts(path, text)
    before = {number: line[:marker.start()] for number, line in enumerate(one_line_end(text).split("\n"), 1)
              if (marker := ALLOW.search(line))}
    alone = {number for number, words in before.items() if ALONE.fullmatch(words)}

    def excused(hit: Hit) -> bool:
        first = hit.lines[0]
        return not (before.keys().isdisjoint(hit.lines)
                    and alone.isdisjoint((first - 1, starts.get(first, first) - 1)))

    return [hit._replace(excused=excused(hit)) for hit in hits]


def read(path: str, text: str) -> Reading:
    """Every hit of one file."""
    wanted = [name for name, category in CATEGORIES.items() if category.hint.search(text)]
    if not wanted or not has_language(path, text):
        return Reading([])
    found, unparsed = blocks(path, text)
    if is_test(path):
        found = [block for block in found if block.part in (COMMENT, DOCSTRING)]
    hits = _once(hit for block in found for hit in _found(path, block, wanted))
    return Reading(_marked(path, text, hits), unparsed)


def _lines(texts: Iterable[str]) -> Counter[str]:
    return Counter(line.strip() for text in texts for line in one_line_end(text).split("\n"))


def new_hits(changes: Iterable[Change], known: Iterable[str] = ()) -> tuple[list[Hit], list[str]]:
    """The residue of every kind the change adds, and one note per Python file that could not be parsed.

    ``known`` holds texts whose lines are old wherever they stand now.
    """
    changed = list(changes)
    came = _lines(change.after for change in changed) - _lines([*known, *(change.before for change in changed)])
    left: Counter[tuple[str, str]] = Counter()
    pending: list[Hit] = []
    notes: list[str] = []
    for change in changed:
        before, after = read(change.source, change.before).hits, read(change.path, change.after)
        if after.unparsed:
            notes.append(f"{change.path}: Python cannot read it, so it was read line by line: {after.unparsed}")
        left.subtract((hit.category, hit.around) for hit in after.hits)
        left.update((hit.category, hit.around) for hit in before)
        stood = Counter((hit.category, hit.words) for hit in before)
        stood.subtract((hit.category, hit.words) for hit in after.hits)
        added = _lines([change.after]) - _lines([change.before])
        text = one_line_end(change.after).split("\n")
        new = {number for number, line in enumerate(text, 1) if line.strip() in added and line.strip() in came}
        pending += [hit for hit in after.hits if stood[hit.category, hit.words] < 0 and not new.isdisjoint(hit.lines)]
    return [hit for hit in pending if left[hit.category, hit.around] < 0], notes


def refusals(hits: Iterable[Hit]) -> list[str]:
    """One line per phrase: its first place, its category, the reason and what to write instead."""
    places: dict[tuple[str, str], list[str]] = {}
    for hit in hits:
        if not hit.excused:
            places.setdefault((hit.category, hit.around), []).append(f"{hit.path}:{hit.lines[0]}")
    lines = []
    for (name, _around), where in places.items():
        copies = f" (also {', '.join(where[1:])})" if where[1:] else ""
        lines.append(f"{where[0]}: {name}: {CATEGORIES[name].reason}; {CATEGORIES[name].instead}{copies}")
    return lines


def run(changes: Iterable[Change], kinds: Iterable[str], known: Iterable[str] = ()) -> int:
    """Print every refusal of these kinds: 0 clean, 1 refused."""
    wanted = set(kinds)
    found, notes = new_hits(changes, known)
    hits = [hit for hit in found if hit.category in wanted]
    refused, excused = refusals(hits), sum(hit.excused for hit in hits)
    for note in notes:
        print(f"::warning::source hygiene: {note}")
    if excused:
        print(f"source hygiene: {excused} added line(s) excused by hygiene-allow")
    if not refused:
        return 0
    print(f"::error::source hygiene: {len(refused)} added line(s) refused")
    print("\n".join(f"  {line}" for line in refused))
    print("A line that must stay as it is: write 'hygiene-allow: <why it must stay>' on it, or alone on the\n"
          "line above; above the first line of a longer text, it covers that text.\n"
          "The rule and its settings: docs/engineering-standards.md, 'Source hygiene'.")
    return 1
