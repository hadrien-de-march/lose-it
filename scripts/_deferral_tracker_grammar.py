"""THE grammar of a deferral tracker's text, read alike by every tool that folds, hashes or grades it (hstack#5769).

Before hstack#5769 three readers each carried their own copy and disagreed on real QTP trackers, parking two fold
ledger PRs (QTP #23681 and #23682):

* the per-parent TITLE: the fold tool read ``Deferred MEDIUM findings from #<parent>`` (end anchored) and
  ``deferred-medium: #<parent> ...``, while QTP's review verifier (``agent_review_original_mediums_fold``) read
  ``(Deferred|Follow-up) MEDIUM(s| findings) from #<parent>``. :func:`per_parent_number` accepts the union, and the
  fold tool, the close check and a consumer's verifier import it;
* the per-parent RECORDS: the fold tool kept only what follows the ``**Source SHA:**`` line, so QTP #22252's opening
  record line ``Deferred MEDIUMs from #22247 ...`` never reached its section and the verifier refused the fold.
  :func:`per_parent_records` keeps every line of the body verbatim but the ``owner:`` and ``**Source SHA:**`` header;
* a LOW HEADING: the originals manifest skipped only ``LOW`` / ``LOW (n)``, so QTP #23139's ``## LOW (advisory,
  carried for the same follow-up)`` item read as an original (115) where the review's item grammar read 114, and
  the review failed closed. :func:`heading_kind` is the item grammar's reading (a LOW, advisory or "also carried"
  heading opens a non-originals block; a MEDIUM or HIGH one reopens the originals);
* a NUMBERED section: QTP #23136's section for #22109 lists ``1. **<title>** (`<file>:<line>`). <text>`` items and
  no ``- [<file>:<line>]`` bullet, which the manifest refused. :func:`numbered_records` reads each top-level numbered
  item whose first line cites a ``path:line`` as one record, and refuses a numbered item that cites none;
* a PATH-ONLY numbered item: QTP #23136's section for #22271 opens ``1. **MEDIUM** `<file>` `<symbol>`: ...``, a
  file and no line, so every follow-up of that tracker failed its review with no verdict (QTP #24125, 2026-12-06).
  With ``path_only`` (the theme section reader's mode, which the writer proves a section with, so the writer and
  every reader agree) such an item is a record of the file alone, line ``None``, exactly as a ``[<file>]`` bracket
  record already is; it stays bound to its section's Source SHA. An item citing neither is still refused;
* a PLAIN fix proposal: a local shadow review writes a record's fix as a ``Fix proposal:`` line (optionally bold) and
  a code fence, with no ``<details>`` line, so the manifest took the proposal into the finding text while the
  review's item grammar stopped at the statement (QTP #25688, tracker #25203). :data:`PROPOSAL_START_RE` is THE end
  of a statement for both, and :func:`drop_plain_proposals` takes such a proposal out of the opener count.

It also holds :func:`review_setting`, the ``review.*`` text settings of ``.hstack.yaml`` those tools obey: every review
runner already stages this module, so a runner whose Python has no PyYAML can read them.

Stdlib only (PyYAML when present) and runner-Python compatible (3.8), like its siblings: the review runner loads it from
``scripts/``.
"""

from __future__ import annotations

import re
import sys
from typing import Dict, List, Optional, Tuple  # noqa: UP035 -- evaluated on the review runner's Python 3.8

#: A per-parent tracker title: the filer's ``Deferred MEDIUM findings from #P``, a session's summarised
#: ``Deferred MEDIUMs from #P: ...`` / ``Follow-up MEDIUM from #P: ...``. A theme tracker never matches.
PER_PARENT_TITLE_RE = re.compile(r"^(?:Deferred|Follow-up) MEDIUM(?:s|\s+findings)?\s+from\s+#(\d+)\b")
#: The older label-prefixed shape, ``deferred-medium: #<parent> <summary>`` (QTP #22252, hstack#5756).
LABELLED_PER_PARENT_TITLE_RE = re.compile(r"^deferred-medium: #(\d+)\b")
#: The per-parent writers' header lines: ``owner: <who>`` (the daemon's shell writer spells it ``Owner:``) and
#: ``**Source SHA:** `<sha>```, each alone on its line.
PER_PARENT_OWNER_RE = re.compile(r"^[Oo]wner: (.+)$")
PER_PARENT_SHA_RE = re.compile(r"^\*\*Source SHA:\*\* `([0-9a-fA-F]{7,40})`[ \t]*$")
#: A heading that opens (or reopens) a block of originals: its text starts with MEDIUM or HIGH.
ORIGINALS_HEADING_RE = re.compile(r"\A(?:(?:source|deferred)\s+)?(?:MEDIUM|HIGH)S?\b", re.IGNORECASE)
#: A heading that opens a block of non-originals. Inside a longer title ``LOW`` is upper case only ("why it is low
#: risk" is prose); a title that is nothing but the severity and its count (``Low (1)``) counts in any case;
#: "advisory" / "also carried" only as the heading's title ("postgres advisory lock" is neutral: fail closed);
#: "fixed in the description" heads the description-only MEDIUMs a writer posts ticked (medium-followups row 6,
#: ``codex_own_pr._theme_description_fixed``): their claim is gone from the PR description, so nothing grades them.
NON_ORIGINALS_HEADING_RE = re.compile(
    r"\bLOW\b|(?i:\A[\W_]*low[\W_]*(?:\d+[\W_]*)?\Z)"
    r"|(?i:\A[\W_]*(?:advisory|also\s+carried|fixed\s+in\s+the\s+description)\b)")
#: A top-level numbered item (at most three spaces of indent), its number and its first line.
_NUMBERED_RE = re.compile(r"^ {0,3}\d{1,4}[.)][ \t]+(\S.*)$")
#: The first ``path:line`` a numbered item's first line cites: the path holds a ``/`` or a ``.``.
_PATH_LINE_RE = re.compile(r"([^\s:\[\]`*()]*[./][^\s:\[\]`*()]*):(\d+)\b")
#: The first backticked file a numbered item's first line names without a line: a ``/`` in it, or a short extension
#: (``date.fromisoformat`` is a call, not a file: its 13-letter suffix is no extension).
#: The whole backtick run delimits it, so a double-backtick code span starts at its first backtick (review of #5876).
_PATH_ONLY_RE = re.compile(
    r"(?<!`)(?P<run>`+)(?P<path>(?:[\w.-]+/)+[\w.-]+|[\w-][\w./-]*\.[A-Za-z][A-Za-z0-9]{0,7})(?P=run)(?!`)"
)
#: What may precede a bare file name (no ``/``) in the citation position: nothing, a bold label (with one ``:``,
#: ``-`` or em-dash separator after it, review of #5876), then an optional opening parenthesis. Further into the
#: prose, ``date.today`` is a call, not the item's file (review of #5875).
_CITATION_PREFIX_RE = re.compile(r"\s*(?:\*\*[^*]+\*\*\s*[:—-]?\s*(?:\(\s*)?)?")
#: A plain fix proposal's opening line: ``Fix proposal:`` alone on its line, optionally bold, optionally indented.
_PLAIN_PROPOSAL = r"(?:\*\*Fix proposal(?::\*\*|\*\*:)|Fix proposal:)[ \t]*$"
PLAIN_PROPOSAL_RE = re.compile(r"^[ \t]*" + _PLAIN_PROPOSAL)
#: THE line that opens a fix proposal and so ends a finding statement: the verdict's ``<details`` line or a plain
#: ``Fix proposal:`` line. The originals manifest (``_own_pr_review_state_manifest._original``) and
#: :func:`numbered_records` both end a statement here, so a record reads the same text on either side.
PROPOSAL_START_RE = re.compile(r"(?m)^[ \t]*(?:<details|" + _PLAIN_PROPOSAL + ")")
#: What ends a numbered item's statement: a sub-bullet (its fix steps), a heading, or a fix proposal.
_STATEMENT_END_RE = re.compile(r"^[ \t]*(?:[-*+][ \t]|#{1,6}[ \t]|<details|" + _PLAIN_PROPOSAL + ")")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
#: A line that only OPENS a code fence, so it ends a numbered statement. A backtick fence's info string holds no
#: backtick (CommonMark): a line starting with an inline triple-backtick span is still the finding's text.
_FENCE_OPENER_RE = re.compile(r"^ {0,3}(?:`{3,}[^`]*|~{3,}.*)$")
#: A code fence line at any indent: a fix proposal's fence sits under its bullet (the manifest's own ``_FENCE_RE``).
_ANY_FENCE_RE = re.compile(r"[ \t]*(`{3,}|~{3,})")

#: One numbered record: its cited file, its line (``None`` for a path-only citation), and its statement.
NumberedRecord = Tuple[str, Optional[int], str]  # noqa: UP006, UP045 -- evaluated at import, on the runner's Python 3.8


def per_parent_number(title: str) -> Optional[int]:  # noqa: UP045
    """The parent PR a per-parent tracker title names, in any shape above; ``None`` for any other title."""
    text = (title or "").strip()
    found = PER_PARENT_TITLE_RE.match(text) or LABELLED_PER_PARENT_TITLE_RE.match(text)
    return int(found.group(1)) if found is not None else None


def per_parent_records(body: str) -> Tuple[Optional[str], str, str]:  # noqa: UP006, UP045
    """``(owner, Source SHA, records)`` of a per-parent tracker body: the records are EVERY line of the body, in
    order and verbatim, but the ``**Source SHA:**`` line and the one ``owner:`` line before it, with the blank line
    each leaves behind folded into its neighbour and the edges stripped. Raises ``ValueError`` naming the defect
    unless the body carries exactly one Source SHA line, at most one ``owner:`` line before it, and a record."""
    lines = body.replace("\r\n", "\n").split("\n")
    shas = [n for n, line in enumerate(lines) if PER_PARENT_SHA_RE.match(line)]
    if len(shas) != 1:
        raise ValueError(f"carries {len(shas)} `**Source SHA:**` lines, not one")
    owners = [n for n in range(shas[0]) if PER_PARENT_OWNER_RE.match(lines[n])]
    if len(owners) > 1:
        raise ValueError(f"carries {len(owners)} `owner:` lines, not one")
    header = {shas[0], *owners}
    kept: List[str] = []  # noqa: UP006
    after_header = False
    for n, line in enumerate(lines):
        if n in header:
            after_header = True
        elif not (after_header and not line.strip() and (not kept or not kept[-1].strip())):
            after_header = after_header and not line.strip()
            kept.append(line)
    records = "\n".join(kept).strip()  # the edges as the pre-#5769 reader cut them, so a folded section re-reads
    if not records:
        raise ValueError("carries no record besides its `owner:` and `**Source SHA:**` lines")
    owner = PER_PARENT_OWNER_RE.match(lines[owners[0]]) if owners else None
    sha = PER_PARENT_SHA_RE.match(lines[shas[0]])
    return (owner.group(1).strip() if owner else None), (sha.group(1).lower() if sha else ""), records


def heading_kind(title: str) -> Optional[bool]:  # noqa: UP045
    """``True`` for a MEDIUM (or HIGH) heading title, ``False`` for a LOW, advisory or "also carried" one, else
    ``None`` (a neutral heading: it ends a non-originals block only at that block's level or above)."""
    if ORIGINALS_HEADING_RE.match(title):
        return True
    return False if NON_ORIGINALS_HEADING_RE.search(title) else None


def _fence_after(line: str, fence: str, pattern: re.Pattern[str] = _FENCE_RE) -> str:
    marker = pattern.match(line)
    if marker is None:
        return fence
    run = marker.group(1)
    if not fence:
        return run
    closes = run[0] == fence[0] and len(run) >= len(fence) and not line[marker.end():].strip()
    return "" if closes else fence


def _item_citation(first_line: str, path_only: bool) -> Tuple[str, Optional[int]]:  # noqa: UP006, UP045
    """The ``(file, line)`` a numbered item's first line cites: its first ``path:line``, else (*path_only*) a
    backticked file with line ``None``: one holding a ``/`` anywhere on the line, a bare file name only in the
    citation position (:data:`_CITATION_PREFIX_RE`); ``ValueError`` naming the item when it cites neither."""
    cited = _PATH_LINE_RE.search(first_line)
    if cited is not None:
        return cited.group(1), int(cited.group(2))
    for named in _PATH_ONLY_RE.finditer(first_line) if path_only else ():
        path = named.group("path")
        if "/" in path or _CITATION_PREFIX_RE.fullmatch(first_line[:named.start()]):
            return path, None
    wanted = "`path:line` or a backticked file" if path_only else "`path:line`"
    raise ValueError(f"numbered item {first_line[:120]!r} cites no {wanted}")


def numbered_records(text: str, *, path_only: bool = False) -> List[NumberedRecord]:  # noqa: UP006
    """Each top-level numbered item of *text* (outside code fences) as ``(file, line, statement)``: the first
    ``path:line`` its first line cites (with *path_only*, else its first backticked file, line ``None``), and its
    first line with its continuation up to a blank line, a sub-bullet, a heading, a code fence, a fix proposal or
    the next item.
    ``[]`` when *text* has no numbered item; ``ValueError`` naming the item when one cites nothing, so an original is
    never silently dropped."""
    records: List[NumberedRecord] = []  # noqa: UP006
    open_item: Optional[List[str]] = None  # noqa: UP006, UP045
    fence = ""
    for line in text.split("\n"):
        opens_fence = not fence and _FENCE_OPENER_RE.match(line) is not None
        item = None if fence else _NUMBERED_RE.match(line)
        if item is not None:
            path, number = _item_citation(item.group(1), path_only)
            open_item = [item.group(1)]
            records.append((path, number, ""))
        elif fence or not line.strip() or opens_fence or _STATEMENT_END_RE.match(line):
            open_item = None
        elif open_item is not None:
            open_item.append(line)
        if open_item is not None:
            records[-1] = (records[-1][0], records[-1][1], " ".join(" ".join(open_item).split()))
        if fence or opens_fence:  # an inline triple-backtick span opens none: the next items are still read
            fence = _fence_after(line, fence)
    return records


def _plain_proposal_end(lines: List[str], start: int) -> Optional[int]:  # noqa: UP006, UP045
    """The index of the last line of the plain proposal opened at *start*: the close of the code fence that follows
    it (blank lines between), or *start* itself when no fence follows; ``None`` when that fence never closes."""
    after = start + 1
    while after < len(lines) and not lines[after].strip():
        after += 1
    if after == len(lines) or _ANY_FENCE_RE.match(lines[after]) is None:
        return start
    fence = _fence_after(lines[after], "", _ANY_FENCE_RE)
    for index in range(after + 1, len(lines)):
        fence = _fence_after(lines[index], fence, _ANY_FENCE_RE)
        if not fence:
            return index
    return None


def statement_before_proposal(text: str) -> str:
    """*text* up to its first fix-proposal header outside a code fence: a header quoted in a fenced example is
    part of the finding and does not end it."""
    fence = ""
    kept: List[str] = []  # noqa: UP006
    for line in text.split("\n"):
        if not fence and PROPOSAL_START_RE.match(line):
            break
        kept.append(line)
        fence = _fence_after(line, fence, _ANY_FENCE_RE)
    return "\n".join(kept)


def drop_plain_proposals(lines: List[str]) -> List[str]:  # noqa: UP006
    """*lines* without each CLOSED plain fix proposal (:data:`PLAIN_PROPOSAL_RE` outside a code fence, then its own
    fence through its close): its code is not a finding, so a ``- [<file>:<line>]`` line in it opens no record. The
    header line itself is kept, so the statement still ends there for both readers. A proposal whose fence never closes keeps its lines, as an unclosed ``<details>`` proposal's are kept."""
    kept: List[str] = []  # noqa: UP006
    fence, index = "", 0
    while index < len(lines):
        end = _plain_proposal_end(lines, index) if not fence and PLAIN_PROPOSAL_RE.match(lines[index]) else None
        if end is not None:
            kept.append(lines[index])  # the header stays: it is the statement boundary both readers stop at
            index = end + 1
            continue
        kept.append(lines[index])
        fence = _fence_after(lines[index], fence, _ANY_FENCE_RE)
        index += 1
    return kept


#: A ``key: value`` line in block style: the key, and its value when it has one (a comment is no value).
_SETTING_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*):(?: +(?:#.*|([^ ].*)))?$")
#: A quoted text without escapes, then a plain text that YAML reads as nothing but text.
_QUOTED_TEXT_RE = re.compile(r"""(?:"([^"\\]*)"|'([^']*)')(?: +#.*)?""")
_BARE_TEXT_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_./-]*)(?: +#.*)?")
_QUOTED = r"""(?:"(?:[^"\\]|\\.)*"|'(?:[^']|'')*')"""
#: The list dashes that open a line, then a key: a quoted one, or a plain one that ends before any comment.
_DASHES_RE = re.compile(r"(?:-(?: +|$))*")
_KEY_RE = re.compile(rf"""(?:{_QUOTED}|[^\s"'\[{{#&*!|>%@`?](?:(?! #).)*?) *:(?: +|$)""", re.A)
#: What a bracketed value is made of: quoted texts, brackets and commas, comments, plain words, blanks.
_FLOW_TOKEN_RE = re.compile(rf"""{_QUOTED}|[\[\]{{}},]|(?<=[\s\[\]{{}},"'])#[^\n]*|[^\s"'\[\]{{}},]+|\s+""", re.S | re.A)
#: YAML's line ends, and the characters it refuses anywhere. Its only blank is the space: a tab separates nothing.
_LINE_END_RE = re.compile("\r\n|[\n\r\x85\u2028\u2029]")
_UNPRINTABLE_RE = re.compile("[^\t\n\r -~\x85\xa0-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
#: The bare words YAML reads as a boolean or as nothing.
_NOT_TEXT = frozenset({"null", "true", "false", "yes", "no", "on", "off"})
_Row = Tuple[int, str, bool]  # noqa: UP006 -- a line's indent, its text, and whether a value above still holds it


def review_setting(config_text: str, key: str) -> Dict[str, object]:  # noqa: UP006
    """``{key: value}`` of ``review.<key>`` in a ``.hstack.yaml`` text, ``{}`` when the file does not set it.

    ``agent-review.sh`` runs its checks under ``/usr/bin/python3 -I``, which has no PyYAML on a macOS runner, so without
    it :func:`_plain_setting` reads the text settings itself. A file the reader in use cannot read raises
    ``ValueError`` with the reason: an unreadable policy is never read as unset."""
    try:
        import yaml  # noqa: PLC0415 -- optional: see above
    except ImportError as exc:
        try:
            return _plain_setting(config_text, key)
        except ValueError as problem:
            raise ValueError(f"{sys.executable} has no PyYAML ({exc}), and the file cannot be read without it: "
                             f"{problem}") from exc
    try:
        data = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise ValueError(f"the file is not parseable YAML: {exc}") from exc
    if data is not None and not isinstance(data, dict):
        raise ValueError("the file is not a mapping")
    review = (data or {}).get("review")
    if review is not None and not isinstance(review, dict):
        raise ValueError("its `review` block is not a mapping")
    return {key: review[key]} if review and key in review else {}


def _plain_setting(config_text: str, key: str) -> Dict[str, object]:  # noqa: UP006
    """:func:`review_setting` without PyYAML, for the one shape these settings have: a block-style ``review:`` mapping
    whose *key* holds one text on its own line. Any other shape on the way to it raises, never a guess. It checks the
    top-level keys and those of ``review``, not the YAML nested below other keys."""
    if _UNPRINTABLE_RE.search(config_text) is not None:
        raise ValueError("it holds a control character")
    block = _setting_of(_rows("\n".join(raw.rstrip(" ") for raw in _LINE_END_RE.split(config_text))), 0, "review")
    if block is None or (block[0] in ("{}", "null", "~") and not block[1]):
        return {}
    if block[0] is not None:
        raise ValueError(f"its `review` block is not a block-style mapping (`review: {block[0]}`)")
    found = _setting_of(block[1], block[1][0][0], key) if block[1] else None
    if found is None:
        return {}
    text = None if found[1] or found[0] is None else _plain_text(found[0])
    if text is None:
        raise ValueError(f"review.{key} is not one text on its own line; write it in quotes")
    return {key: text}


def _rows(text: str) -> List[_Row]:  # noqa: UP006
    """The lines of *text* but blanks and comments. A line below a plain or block text and deeper than it is that text:
    its quotes open nothing."""
    rows: List[_Row] = []  # noqa: UP006
    start, closed, text_column = 0, 0, sys.maxsize
    for line in text.split("\n"):
        body = line.lstrip(" ")
        depth, held = len(line) - len(body), start < closed
        if body and not body.startswith("#") and (rows or body != "---"):
            rows.append((depth, body, held))
            if not held and depth <= text_column:
                text_column, closed = _value_end(text, start, depth)
        start += len(line) + 1
    return rows


def _value_end(text: str, start: int, depth: int) -> Tuple[int, int]:  # noqa: UP006
    """Of the line at *start*: the column its plain or block text hangs from (``sys.maxsize`` without one), and where
    its quoted or bracketed value ends, on this line or below."""
    stop = (text + "\n").index("\n", start)
    dashes = _DASHES_RE.match(text, start + depth, stop)
    at = dashes.end() if dashes else start + depth
    column = text.rindex("-", start, at) - start if at > start + depth else None
    key = _KEY_RE.match(text, at, stop)
    if key is not None:
        column, at = at - start, key.end()
    if at == stop or text[at] == "#":
        return sys.maxsize, at
    if text[at] in "\"'[{":
        end = _closing(text, at)
        if re.match(r" *(?:#|\n|$)", text[end:]) is None:
            raise ValueError(f"{text[start:stop].strip()!r} holds more than one value")
        return sys.maxsize, end
    if column is None or text[at] in "&*!?%@`":
        raise ValueError(f"{text[start:stop].strip()!r} is not a plain `key: value` line")
    return column, at


def _closing(text: str, at: int) -> int:
    """Where the quoted or bracketed value that opens at *at* ends; one that never does, or a quote in the middle of a
    plain word of a bracketed one, raises."""
    opened, last, spaced = "", ",", False
    token = _FLOW_TOKEN_RE.match(text, at)
    while token is not None:
        word = token.group()
        starts = last in ("[", "{", ",", ":") or (spaced and last.endswith(":"))
        if word[0] in "\"'" and not starts:
            break
        if word in ("[", "{"):
            opened += word
        elif word in ("]", "}"):
            if opened[-1:] + word not in ("[]", "{}"):
                break
            opened = opened[:-1]
        if not opened:
            return token.end()
        spaced = word[0] in " \t\n#" or (starts and word[0] in "&!")  # an anchor or a tag comes before its value
        last = last if spaced else word
        token = _FLOW_TOKEN_RE.match(text, token.end())
    raise ValueError(f"no end was found for the value that opens at {text[at:].splitlines()[0]!r}")


def _setting_of(rows: List[_Row], indent: int, name: str  # noqa: UP006
                ) -> Optional[Tuple[Optional[str], List[_Row]]]:  # noqa: UP006, UP045
    """``(its inline value or None, the rows below it)`` of the key *name* among the block-style keys at *indent*;
    ``None`` when absent. A key set twice, a row at that level that is no ``key: value`` line, or one that reads like
    a key inside a quoted or bracketed value, raises."""
    found: Optional[Tuple[Optional[str], List[_Row]]] = None  # noqa: UP006, UP045
    current = None
    for depth, text, held in rows:
        key = _SETTING_RE.match(text) if depth == indent else None
        below = depth > indent or held or text.startswith("- ")  # a list may sit at its key's own indent
        if key is None and (current is None or depth < indent and not held or not below):
            raise ValueError(f"{text!r} is not a `key: value` line")
        if key is None:
            if current == name and found is not None:
                found[1].append((depth, text, held))
            continue
        if held:
            raise ValueError(f"{text!r} is inside the quoted or bracketed value of `{current}`")
        current = key.group(1)
        if current == name and found is not None:
            raise ValueError(f"`{name}` is set twice")
        found = (key.group(2), []) if current == name else found
    return found


def _plain_text(value: str) -> Optional[str]:  # noqa: UP045
    """The text a YAML *value* written on one line holds, ``None`` when it may be anything else than a text."""
    quoted = _QUOTED_TEXT_RE.fullmatch(value)
    if quoted is not None:
        return quoted.group(1) if quoted.group(1) is not None else quoted.group(2)
    bare = _BARE_TEXT_RE.fullmatch(value)
    return bare.group(1) if bare is not None and bare.group(1).lower() not in _NOT_TEXT else None
