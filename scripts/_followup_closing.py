"""What the text of a follow-up says about the finding list (tracker issue) it closes, and the two refusals.

A pull request absorbed by another one says ``Superseded by #<N>``; if it still closes the list, its merge closes the
findings although their fix is in the other one. The CI check, the merge gate and the seal of a theme tracker read it
here. Only a sentence that opens with the words, or whose subject is this pull request, counts, wrapped or not: "This
branch is now superseded by #12", never "its section of #8 was superseded by #12". Stdlib only, Python 3.8."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Set

from _deferral_theme_close import body_prose

_SPACE = r"\s{0,20}"  # bounded: two of them side by side try every split
#: What may stand before a statement: a heading or list mark, a checkbox, a bracket.
_LEAD = r"\s*(?:#{1,6}\s+|[-+]\s+|\d+[.)]\s+)?(?:\[[ xX]\]\s+)?[(\[]?"
#: What only changes the look of a text: emphasis marks (an underscore inside a word is none), and their HTML tags.
_EMPHASIS_RE = re.compile(r"\*+|(?<!\w)_{1,3}|_{1,3}(?!\w)|</?(?:b|i|em|strong)>", re.IGNORECASE)
#: A link, whose words stand for it; bounded, so that a row of open brackets is not read again from each of them.
_LINK_RE = re.compile(r"\[([^\[\]\n]{1,300})\]\([^()\s]{0,500}\)")
#: Words that leave "is superseded" as it is. Never "partly" or "not": they change what the sentence says.
_ADVERBS = r"(?:(?:now|just|fully|entirely|completely|wholly|already|since|also|therefore|thus|recently|meanwhile)\s+)*"
_DECLARED_RE = re.compile(
    _LEAD
    + r"(?:(?:status|state|note|update)" + _SPACE + "[:–—-]" + _SPACE + ")?"
    + r"(?:this\s+(?:draft\s+)?(?:PR|pull\s+request|branch|follow-?up|change)(?:\s+\(?#\d+\)?)?"
    + r"\s+(?:is|was|got|has\s+" + _ADVERBS + r"been)\s+" + _ADVERBS + ")?"
    + r"superseded\s+by" + _SPACE + r"[\[<]?(?:(?:the\s+)?(?:PR|pull\s+request)\s+)?[\[<]?"
    + r"(?:#|https://github\.com/[\w.-]+/[\w.-]+/(?:pull|issues)/)(\d+)(?!['’\w])",
    re.IGNORECASE,
)
#: A line that ends on a negation: what follows it is what it denies, whatever its first letter.
_NEGATION_RE = re.compile(r"(?:\b(?:not|never|no\s+longer)|n['’]t)(?:\s+(?:yet|been|being))?$", re.IGNORECASE)
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")
#: The other places inside a paragraph where a statement can start, when it names this pull request itself: after a full
#: stop in lower case, a colon, a semicolon, a dash, an opening bracket. "Superseded by" alone speaks there of what
#: stands before it, and "this change" may be a finding's. Inline code is no place for one: it shows an example.
_CLAUSE_RE = re.compile(
    r"(?:(?<=[.!?])\s+|(?:[:;(\[–—]|\s-{1,3}\s)" + _SPACE + ")"
    + r"(?=this\s+(?:draft\s+)?(?:PR|pull\s+request|branch|follow-?up)\b)", re.IGNORECASE)
#: What can open inline code, a run of backticks, or keep one from it, a backslash.
_TICKS_RE = re.compile(r"\\[\\`]|`+")
#: The same, and where a backtick may be part of an address: a link, the line that defines one, a tag, a bare address.
_TICKS_OR_ADDRESS_RE = re.compile(
    _TICKS_RE.pattern + r"|(?:\[[^\[\]\n]{0,300})?\]\((?:[^()\n]|\([^()\n]{0,200}\)){0,500}\)"
    r"|^ {0,3}\[[^\[\]\n]{1,300}\]:[^\n]{0,1000}|</?[a-z][^<>]{0,500}>|https?://[^\s<>]{1,1000}",
    re.IGNORECASE | re.MULTILINE)
#: The end of a text that announces an example: what follows declares nothing.
_EXAMPLE_RE = re.compile(r"\b(?:e\.g\.|for example|for instance|such as)[\s:;,(\[–—-]{0,20}$", re.IGNORECASE)
#: A line that starts a block of its own, so it never continues the sentence above it.
_BLOCK_RE = re.compile(r"\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|\|)")
#: A line that opens with a bracket, which speaks of what stands before it; a checkbox is none.
_BRACKET_RE = re.compile(r"[(\[](?![ xX]\]\s)")
_HEADING_RE = re.compile(r"\s*#{1,6}\s")
#: A line that is only a rule, or the underline of a heading.
_RULE_RE = re.compile(r"\s*(?:=+|-+|(?:[-*_]\s*){3,})\s*")
#: The second line of a table; the outer pipes are optional.
_TABLE_RULE_RE = re.compile(r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*")
#: A whole line that is a statement without a full stop: ``Fixes #7``, ``Sections: #1, #2``.
_REFERENCE_RE = re.compile(
    r"\s*(?:[-*+]\s+)?(?:[A-Za-z][\w -]*:\s*[^\s,]+(?:,\s*[^\s,]+)*"
    r"|(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|refs?):?\s+#\d+(?:,\s*(?:\w+\s+)?#\d+)*)\s*", re.IGNORECASE)


def _cells(line: str) -> int:
    return len(line.replace("\\|", "").strip().strip("|").split("|"))


def _outside_tables(lines: list[str]) -> Iterator[str]:
    """*lines*, each table as one empty line: a header, its rule, and every line with a pipe below them."""
    index = 0
    while index < len(lines):
        header, rule = lines[index], lines[index + 1] if index + 1 < len(lines) else ""
        if "|" in header and "|" in rule and _TABLE_RULE_RE.fullmatch(rule) and _cells(header) == _cells(rule):
            index += 2
            while index < len(lines) and "|" in lines[index]:
                index += 1
            yield ""
        else:
            yield header
            index += 1


def _paragraphs(prose: str) -> Iterator[list[str]]:
    """The lines of *prose* that belong together: a sentence can go on over a line break, never over a block."""
    paragraph: list[str] = []
    for line in [*_outside_tables(prose.splitlines()), ""]:
        ends = not line.strip() or _RULE_RE.fullmatch(line) is not None
        if paragraph and (ends or _BLOCK_RE.match(line) or _HEADING_RE.match(paragraph[-1])):
            yield paragraph
            paragraph = []
        if not ends:
            paragraph.append(line)


def _without_code(text: str, opens: re.Pattern[str]) -> str:
    """*text* with each character of its inline code as a backtick, line breaks kept. As in Markdown, code ends at a run
    of exactly as many backticks as opened it: any other pairing could hide a statement between two spans. An address
    that *opens* finds outside code loses its backticks."""
    runs: dict[int, list[int]] = {}
    for run in re.finditer("`+", text):
        runs.setdefault(len(run.group()), []).append(run.start())
    masked, at = "", 0
    while (opened := opens.search(text, at)) is not None:
        ticks, size = opened.group(), len(opened.group())
        if ticks[0] not in "\\`":
            masked, at = masked + text[at:opened.start()] + ticks.replace("`", ""), opened.end()
            continue
        same = [] if ticks[0] == "\\" else runs.get(size, [])
        closing = bisect_left(same, opened.end())
        end = same[closing] + size if closing < len(same) else opened.end()
        masked += text[at:opened.start()] + (
            re.sub(r"[^\n]", "`", text[opened.start():end]) if end > opened.end() else ticks)
        at = end
    return masked + text[at:]


def _words(line: str) -> str:
    """*line* as a reader sees it: without emphasis marks, and a link as its words. So no rule below has to allow for a
    mark at each place where one can stand."""
    return _EMPHASIS_RE.sub("", _LINK_RE.sub(r"\1", line)).strip()


def _continues(line: str, previous: str) -> bool:
    """Whether *line* opens in the middle of the sentence of *previous*, the line above it."""
    return _BRACKET_RE.match(line) is not None or _NEGATION_RE.search(previous) is not None or (
        line[:1].islower() and _REFERENCE_RE.fullmatch(previous) is None
        and not previous.endswith((".", "!", "?")))


def _declared_in(paragraph: list[str]) -> int | None:
    """The number of the first statement of *paragraph*. A backtick in an address opens code in some places and not in
    others, so the text is read both ways, and a statement in either one counts."""
    text = "\n".join(paragraph)
    readings = dict.fromkeys(_without_code(text, opens) for opens in (_TICKS_RE, _TICKS_OR_ADDRESS_RE))
    found = (_first_statement(reading) for reading in readings)
    return next((number for number in found if number is not None), None)


def _first_statement(text: str) -> int | None:
    """The number of the first statement of *text*; one can start with a sentence, or with a line that does not go on
    with the line above it, and run over any line break."""
    joined, starts = "", [0]
    lines = [_words(line.strip().rstrip("\\")) for line in text.split("\n")]
    for number, line in enumerate(lines):
        if number and not _continues(line, lines[number - 1]):
            starts.append(len(joined))
        joined += line + " "
    starts += [found.end() for pattern in (_SENTENCE_END_RE, _CLAUSE_RE) for found in pattern.finditer(joined)]
    matches = (_DECLARED_RE.match(joined, start) for start in sorted(starts)
               if _EXAMPLE_RE.search(joined, max(0, start - 40), start) is None)
    return next((int(match.group(1)) for match in matches if match is not None), None)


def superseded_by(body: str) -> int | None:
    """The number of the pull request that *body* says supersedes its own, or ``None``."""
    found = (_declared_in(paragraph) for paragraph in _paragraphs(body_prose(body)))
    return next((number for number in found if number is not None), None)


def superseded_refusal(body: str, closes: Iterable[int]) -> str | None:
    """Why a pull request that closes the issues *closes* may not: its *body* says it is superseded. One line."""
    absorbed, issues = superseded_by(body), sorted(set(closes))
    if absorbed is None or not issues:
        return None
    named = ", ".join(f"#{number}" for number in issues)
    return (f"the PR body says that this PR is superseded by #{absorbed}, but the PR closes {named}: its merge would "
            f"close the findings although their fix is in #{absorbed}. Drop the closing keyword or sidebar link "
            f"(`Refs #<number>` keeps the reference) and let #{absorbed} close it; if this PR is not superseded, drop "
            "that sentence")


def unclosed_refusal(title: str, number: int, closed: Set[int], *, is_fix: bool) -> str:
    """Why a follow-up that closes no tracker is refused; *number* is its title's, a tracker (*is_fix*) or a parent."""
    what, line = ((f"tracker issue #{number}", f"Fixes #{number}") if is_fix else
                  (f"the tracker of parent #{number}", "Fixes #<tracker issue number>"))
    closes = ", ".join(f"#{n}" for n in sorted(closed)) or "nothing"
    hint = "" if closed else ("  GitHub listed NO closing issue: if the body has a closing keyword, the token lacks "
                              "`issues: read`.\n")
    return (
        f"title '{title}' is a deferral follow-up, but GitHub says this PR does not close {what} (closes: {closes}).\n"
        f"{hint}"
        f"  Add the line '{line}' to the PR body, or, when only part of the tracker is fixed,\n"
        f"  'Refs #<tracker>' plus a line 'Partial: <what remains>' (an advisory line match). Merging as is leaves\n"
        f"  the deferred-medium tracker open although the fix has landed."
    )
