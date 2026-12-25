"""``review.test_only_high``: a verdict whose every HIGH lies in declared test files defers like a MEDIUM one.

Founders' decision, 2026-12-23: when a review finds a serious problem only in a test file and the program itself is
right, the change merges at once and the test is repaired in a follow-up the same day. A HIGH in the program still
blocks. The setting is off unless the base branch turns it on::

    review:
      test_only_high:
        defer: true
        paths: ["tests/**/test_*.py"]
        exclude: ["tests/support/**", "**/conftest.py"]

Two pure steps, for every reader of the HIGH count to share so they cannot disagree:

* :func:`parse_test_only_high` reads the setting. A file is a test only when ``paths`` declares it and ``exclude``
  does not; nothing is guessed from a file's name.
* :func:`fold_verdict` rewrites a deferrable verdict: each HIGH record moves to the MEDIUM section, still tagged
  ``[HIGH]``, and the two header counts follow. A reader then takes its existing MEDIUM deferral route on the
  result, records and digests included. Any doubt leaves the verdict as it was, so the HIGH blocks.

Guard tests: tests/test_review_test_only_high.py
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable
from dataclasses import dataclass

from _own_pr_review_state_records import extract_finding_citations

KEY = "review.test_only_high"
KEYS = ("defer", "paths", "exclude")

_SEVERITIES = ("DESIGN_CONFLICT", "HIGH", "MEDIUM", "LOW")
_SECTION_END_RE = re.compile(r"^#{1,3}[ \t]", re.MULTILINE)
#: A citation that reads as ONE file: ``[path]``, ``[path:12]`` or ``[path:12-20]``.
_CITATION_RE = re.compile(r"\A\[([A-Za-z0-9_@+.\-/]+)(?::\d+(?:-\d+)?)?\]\Z")
_EXTENSIONS = (
    "py|pyi|sh|bash|zsh|ts|tsx|mts|cts|js|jsx|mjs|cjs|json|jsonl|ya?ml|toml|sql|j2|css|scss|html|md|cfg|ini|plist|"
    "conf|service|timer|txt|csv|lock|go|rs|java|rb|c|h|cpp|swift|tf|env"
)
#: Any file name in the text: an optional folder path, then a name with a known extension.
_FILE_TOKEN_RE = re.compile(
    rf"(?<![A-Za-z0-9_@+.\-/])[A-Za-z0-9_@+.\-/]*[A-Za-z0-9_@+\-]\.(?:{_EXTENSIONS})(?![A-Za-z0-9_])", re.IGNORECASE
)
#: The mark of an added or removed line in a proposed diff: no part of the path or name that follows it.
_DIFF_MARK_RE = re.compile(r"^([ \t]*)[+\-](?=[^+\-\s])", re.MULTILINE)
_DOTTED_RE = re.compile(r"(?<![A-Za-z0-9_./\-])[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
#: Any run of characters that could be a repository path, whatever its extension.
_WORD_RE = re.compile(r"[A-Za-z0-9_@+.\-/]+")
#: The ``a/`` and ``b/`` git puts before a path, on a unified diff's own header lines only.
_DIFF_OLD_RE = re.compile(r"^([ \t]*(?:---|diff --git)[ \t]+)a/", re.MULTILINE)
_DIFF_NEW_RE = re.compile(r"^([ \t]*(?:\+\+\+[ \t]+|diff --git[ \t]+\S+[ \t]+))b/", re.MULTILINE)


#: The files a unified diff names on its header lines: known by their place, not by an extension or the base's file
#: list, which cannot hold a file the pull request adds.
_DIFF_FILE_RE = re.compile(
    r"^[ \t]*(?:---|\+\+\+|diff --git|(?:rename|copy) (?:from|to))[ \t]+(\S.*?)[ \t]*$", re.MULTILINE)


class TestOnlyHighError(ValueError):
    """The base's ``review.test_only_high`` cannot be read as written."""

    __test__ = False


@dataclass(frozen=True)
class TestOnlyHigh:
    """The setting as the base declares it; the default is off."""

    __test__ = False

    defer: bool = False
    paths: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def declares(self, path: str) -> bool:
        """Whether *path* is a declared test file: in ``paths``, not in ``exclude``, with no ``.`` or ``..`` step."""
        if any(part in ("", ".", "..") for part in path.split("/")):
            return False
        return _any_match(self.paths, path) and not _any_match(self.exclude, path)


@dataclass(frozen=True)
class Fold:
    """What :func:`fold_verdict` decided: the body to read, how many HIGHs it moved, and why it moved none."""

    body: str
    moved: int = 0
    reason: str = ""


@functools.lru_cache(maxsize=256)
def glob_regex(glob: str) -> re.Pattern[str]:
    """*glob* over a repository path: ``**/`` is zero or more folders, ``*`` and ``?`` stay inside one name."""
    out, index = "", 0
    while index < len(glob):
        if glob.startswith("**/", index):
            out, index = out + "(?:[^/]+/)*", index + 3
        elif glob.startswith("**", index):
            out, index = out + ".*", index + 2
        else:
            out += {"*": "[^/]*", "?": "[^/]"}.get(glob[index], re.escape(glob[index]))
            index += 1
    return re.compile(rf"\A{out}\Z")


def _any_match(globs: tuple[str, ...], path: str) -> bool:
    return any(glob_regex(glob).match(path) for glob in globs)


def parse_test_only_high(review: dict[object, object], where: str) -> TestOnlyHigh:
    """The setting inside the ``review`` mapping of *where*; absent is off, anything malformed is refused."""
    if "test_only_high" not in review:
        return TestOnlyHigh()
    block = review["test_only_high"]
    if not isinstance(block, dict):
        raise TestOnlyHighError(f"{where}: `{KEY}` must be a mapping of {', '.join(KEYS)}; got {block!r}")
    unknown = sorted(str(key) for key in block if key not in KEYS)
    if unknown:
        raise TestOnlyHighError(f"{where}: `{KEY}` has unknown keys: {', '.join(unknown)}; allowed: {', '.join(KEYS)}")
    defer = block.get("defer", False)
    if not isinstance(defer, bool):
        raise TestOnlyHighError(f"{where}: `{KEY}.defer` must be true or false; got {defer!r}")
    paths = _globs(block.get("paths", []), f"{where}: `{KEY}.paths`")
    if defer and not paths:
        raise TestOnlyHighError(f"{where}: `{KEY}.defer` is true but `{KEY}.paths` is empty: declare the test files")
    return TestOnlyHigh(defer=defer, paths=paths, exclude=_globs(block.get("exclude", []), f"{where}: `{KEY}.exclude`"))


def _globs(raw: object, name: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise TestOnlyHighError(f"{name} must be a list of file patterns; got {raw!r}")
    for glob in raw:
        if not isinstance(glob, str) or not glob.strip() or glob != glob.strip():
            raise TestOnlyHighError(f"{name} holds {glob!r}, which is not a file pattern")
        if any(part in ("", ".", "..") for part in glob.split("/")):
            raise TestOnlyHighError(f"{name} holds {glob!r}: a pattern is relative to the repository root")
    return tuple(str(glob) for glob in raw)


def read_test_only_high(
    base_ref: str = "main", *, show_base: Callable[[str], str | None] | None = None
) -> TestOnlyHigh:
    """The setting of the BASE branch's ``.hstack.yaml``, never the pull request's own copy; malformed raises."""
    from _own_pr_review_state_policy import ReviewKnobError, _fix_policy_review_mapping
    from _own_pr_review_state_round_cap import (
        _injected_source,
        _read_base_config,
        checkout_config_source,
        run_command,
    )

    source = _injected_source(show_base) if show_base is not None else checkout_config_source(run_command)
    text = _read_base_config(base_ref, "test_only_high", source)
    review = _fix_policy_review_mapping(base_ref, text, "test_only_high")
    try:
        return parse_test_only_high(review, f"origin/{base_ref}:.hstack.yaml")
    except TestOnlyHighError as exc:
        raise ReviewKnobError(str(exc)) from exc


def fold_verdict(body: str, policy: TestOnlyHigh, *, is_followup: bool, program_files: frozenset[str]) -> Fold:
    """*body* with its HIGHs moved to MEDIUM when every one lies only in declared test files; else *body* unchanged.

    A follow-up never defers a HIGH: the ones it carries from its parent are due in it. *program_files* lists the files
    of the base and those the pull request changes: it tells a file named in prose, and the file a dotted module name
    (``app.sizing.engine``) stands for.
    """
    if not policy.defer:
        return Fold(body)
    headers = [_single_header(body, severity) for severity in _SEVERITIES]
    if any(header is None for header in headers):
        return Fold(body, reason="the verdict does not carry each severity header exactly once")
    design, high, medium, _low = (int(header.group(1)) if header else 0 for header in headers)
    if high == 0:
        return Fold(body)
    if design > 0:
        return Fold(body, reason="a DESIGN_CONFLICT is never deferred")
    if is_followup:
        return Fold(body, reason="a follow-up fixes its HIGHs in place")
    records = _high_records(_section(body, headers[1]))
    if records is None or len(records) != high:
        return Fold(body, reason=f"the HIGH section does not read as {high} finding record(s)")
    problems = [problem for record in records if (problem := _record_problem(record, policy, program_files))]
    if problems:
        return Fold(body, reason=problems[0])
    return Fold(_moved(body, records, medium), moved=len(records))


def _single_header(body: str, severity: str) -> re.Match[str] | None:
    """The ``### <severity> (N)`` header when the body carries exactly one line opening with that severity."""
    lines = list(re.finditer(rf"^### {severity}\b[^\n]*$", body, re.MULTILINE))
    if len(lines) != 1:
        return None
    return re.compile(rf"### {severity} \((\d+)\)[^\n]*").match(body, lines[0].start())


def _section(body: str, header: re.Match[str] | None) -> str:
    """The text under *header* up to the next heading of level 1 to 3."""
    if header is None:
        return ""
    rest = body[header.end():]
    end = _SECTION_END_RE.search(rest)
    return rest[: end.start()] if end else rest


def _high_records(section: str) -> list[str] | None:
    """Each record: a ``- [`` opener at the margin and what is indented under it. ``None`` when the section holds
    anything else at the margin, or when the merge gate's own extraction counts the records differently."""
    records: list[list[str]] = []
    for line in section.split("\n"):
        if line.startswith("- ["):
            records.append([line])
        elif records and (not line.strip() or line[0] in " \t"):
            records[-1].append(line)
        elif line.strip():
            return None
    if len(extract_finding_citations(section)) != len(records):
        return None
    return ["\n".join(lines).rstrip() for lines in records]


def _record_problem(record: str, policy: TestOnlyHigh, program_files: frozenset[str]) -> str:
    """Why this HIGH may not be deferred; empty when it lies only in declared test files."""
    citation = extract_finding_citations(record)[0]
    match = _CITATION_RE.match(citation)
    if match is None:
        return f"HIGH {citation} names no single readable file"
    path = match.group(1)
    if not policy.declares(path):
        return f"HIGH {citation} is not in a file {KEY} declares"
    text = _DIFF_NEW_RE.sub(r"\1", _DIFF_OLD_RE.sub(r"\1", record))
    headers = [name for line in _DIFF_FILE_RE.findall(text) for name in line.split() if name != "/dev/null"]
    prose = _FILE_TOKEN_RE.findall(text) + _tree_names(text, program_files)
    # In prose ``test_a.py`` is short for the cited file, unless a file of that very path exists; a diff header is a
    # whole path, never short for another.
    others = headers + [token for token in prose if token in program_files or not path.endswith("/" + token)]
    for token in others:
        if token != path and not policy.declares(token):
            return f"HIGH {citation} also names {token}, which {KEY} does not declare"
    for name in _DOTTED_RE.findall(_DIFF_MARK_RE.sub(r"\1", record)):
        module = _module_file(name, program_files, policy)
        if module:
            return f"HIGH {citation} also names {name}, the program file {module}"
    return ""


def _tree_names(text: str, files: frozenset[str]) -> list[str]:
    """What *text* names of *files* whatever the extension (``backend/app/Dockerfile``, or ``Dockerfile`` alone).

    A longer path that ends in a file's own (``/srv/checkout/deploy/run``, a link) names it too. A bare name counts when
    it holds a dot or a capital letter: a file called ``run`` is also an ordinary word. A word that is itself a file's
    whole path names that file only, never another one whose path it ends with.
    """
    bare = {name for path in files if "." in (name := path.rsplit("/", 1)[-1]) or name != name.lower()}
    both = text + "\n" + _DIFF_MARK_RE.sub(r"\1", text)  # both: a file's own name may start with a sign
    words = [word.removeprefix("./").rstrip(".-/") for word in _WORD_RE.findall(both)]
    named = [word for word in words if word in files or word.rsplit("/", 1)[-1] in bare]
    for word in words:
        if word in files:
            continue
        parts = word.split("/")
        named += [tail for i in range(1, len(parts) - 1) if (tail := "/".join(parts[i:])) in files]
    return named + sorted(path for path in files if not _WORD_RE.fullmatch(path) and path in text)


def _module_file(name: str, files: frozenset[str], policy: TestOnlyHigh) -> str:
    """The undeclared file a dotted *name* reads as (``pkg.mod`` or ``pkg.mod.attribute``), or an empty string."""
    parts = name.split(".")
    for length in range(len(parts), 1, -1):
        stem = "/".join(parts[:length])
        for tail in (f"{stem}.py", f"{stem}/__init__.py"):
            hits = sorted(path for path in files if path == tail or path.endswith("/" + tail))
            outside = [path for path in hits if not policy.declares(path)]
            if outside:
                return outside[0]
    return ""


def _moved(body: str, records: list[str], medium: int) -> str:
    """*body* with *records* appended to the MEDIUM section, tagged ``[HIGH]``, and both header counts updated."""
    tagged = "\n".join(record if record.startswith("- [HIGH] ") else "- [HIGH] " + record[2:] for record in records)
    emptied = _with_section(body, "HIGH", 0, "_None._")
    kept = _section(emptied, _single_header(emptied, "MEDIUM")).strip("\n")
    text = tagged if kept.strip() in ("", "_None._") else f"{kept}\n{tagged}"
    return _with_section(emptied, "MEDIUM", medium + len(records), text)


def _with_section(body: str, severity: str, count: int, text: str) -> str:
    header = _single_header(body, severity)
    if header is None:
        raise TestOnlyHighError(f"the verdict carries no single {severity} header to rewrite")
    end = header.end() + len(_section(body, header))
    return f"{body[:header.start()]}### {severity} ({count})\n{text}\n\n{body[end:]}"
