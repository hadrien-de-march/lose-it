"""The brief of a session review: what one pinned reviewer reads, rebuilt byte for byte by the review job.

The session's Mac and the review job build it from the same inputs and compare one checksum, that of ``INDEX.txt``,
which lists every other file with its size and sha256. So everything here is a function of its arguments and of git
objects: no clock, no path, no locale, no configuration. Every slice is fenced with the run id, unknown to the author
when the change was written: text inside a fence is data. Characters that show nothing or reorder text are written out.
Python 3.8 and the standard library only.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import session_review_context
import session_review_reach
from session_review_context import Uses, diff_text, files_text, visible
from session_review_git import Left, PinnedDiff, blob, neutral_repo, pinned_diff, text_files
from session_review_reach import ChosenTests, Helpers, choose_tests

SLICE_BYTES = 40_000
#: A longer line is cut: one read gives whole lines and at most 25,000 tokens, so a slice has to be readable in parts.
LINE_BYTES = 8_000
REVIEWER_MODEL = "claude-opus-5-6"
BRIEF_FOLDER = "<brief folder>"
BOT = "github-actions[bot]"
#: Starts the id of a tracker's finding in EARLIER.txt.
ORIGINAL = "original-"

PROMPT = (
    "Budget override: review of the session's own pull request (founders' decision, 24 December 2026)\n"
    "Task class: investigation\n"
    "Tier override: pinned reviewer, one model for every review\n"
    "Scope: review run {run_id} of {repo} at {head}\n"
    "Waits: foreground chunks of at most 150 s on the last brief file being read; never end the turn while it runs\n"
    "Handoff: 45 tool calls, PROGRESS.md in {folder}\n"
    "Read {folder}/INDEX.txt (sha256 {brief_sha256}), then every file it lists, and answer as your instructions say."
)
#: Follows the review rules when EARLIER.txt lists a finding: the reviewer's own instructions name no place for
#: evidence.
GRADING = """

## The grades of EARLIER.txt in this review

Each entry of `earlier` in your answer has one more key, `citation`: the evidence for its state, and nothing else in it.
- `resolved`: read the finding, then the code at the head, and cite the place that repairs it as `path:line`: a line
  that the DIFF files show, with its number at the head. Several places: `a.py:12, b.py:30`. Three more forms count:
  `Deleted: <path>` when the change deletes the finding's own file, `restored:<path>` when that file is again as the
  merge base has it, `PR body` for a finding on the text of the pull request.
- `unresolved`: the place where the finding still stands.
- `not_applicable`: why the finding was wrong. It stays open all the same: only a server reviewer withdraws a finding.
A `resolved` without a citation counts as unresolved, and a program checks that the change holds the cited line. The
title, the text and a ledger row are claims, not evidence: look at the code they speak of.
"""
_FIELDS = {"run_id": r"[0-9]{1,20}", "repo": r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", "head": r"[0-9a-f]{40}",
           "folder": r"[^\n]{1,300}", "brief_sha256": r"[0-9a-f]{64}"}


class BriefError(ValueError):
    """The brief cannot be built from these inputs."""


@dataclass(frozen=True)
class Earlier:
    """One blocking finding of an earlier review, for the reviewer to grade."""

    id: str
    severity: str
    path: str
    line: int
    text: str
    #: The sha256 of the pull request's text that this review judged, as it recorded it; "" when it did not.
    judged_text: str = ""


@dataclass(frozen=True)
class BriefInput:
    """Everything a brief depends on beside the git objects."""

    repo: str
    run_id: str
    base: str
    head: str
    title: str
    body: str
    prompt_rules: str
    earlier: tuple[Earlier, ...] = ()
    #: Made by another session, so ``earlier`` holds more than the findings of the newest verdict.
    lent: bool = False


@dataclass(frozen=True)
class Brief:
    """The files in reading order, ``INDEX.txt`` first; ``sha256`` is that of ``INDEX.txt``."""

    files: tuple[tuple[str, bytes], ...]
    sha256: str
    diff: PinnedDiff
    body_sha256: str

    @property
    def names(self) -> tuple[str, ...]:
        """The file names, in reading order."""
        return tuple(name for name, _content in self.files)


@dataclass(frozen=True)
class Material:
    """What a brief takes from git: the diff, the changed files in full, the functions the change calls, the uses of
    changed names, the tests to run beside the review, and all that was left out."""

    diff: PinnedDiff
    files: str
    helpers: str
    refs: str
    tests: ChosenTests
    left: Left


@dataclass(frozen=True)
class PromptFields:
    """The values between the fixed words of a launch prompt."""

    run_id: str
    repo: str
    head: str
    folder: str
    brief_sha256: str


def render_prompt(run_id: str, repo: str, head: str, folder: str, brief_sha256: str) -> str:
    """The one prompt a reviewer may be launched with."""
    return PROMPT.format(run_id=run_id, repo=repo, head=head, folder=folder, brief_sha256=brief_sha256)


def prompt_fields(prompt: str) -> PromptFields | None:
    """The values of an exact prompt, None for any other text."""
    pattern, seen = "", set()
    for part in re.split(r"(\{\w+\})", PROMPT):
        name = part[1:-1]
        if part.startswith("{") and name in _FIELDS:
            pattern += f"(?P={name})" if name in seen else f"(?P<{name}>{_FIELDS[name]})"
            seen.add(name)
        else:
            pattern += re.escape(part)
    found = re.fullmatch(pattern, prompt)
    return PromptFields(**found.groupdict()) if found else None


def normalise(text: str) -> str:
    """LF line ends, no white space at a line's end, no blank lines at the end."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).rstrip("\n")


def sha256_text(text: str) -> str:
    """The sha256 of the text's UTF-8 bytes."""
    return hashlib.sha256(text.encode("utf-8", "backslashreplace")).hexdigest()


def body_sha256(body: str) -> str:
    """The sha256 of a pull request body once normalised."""
    return sha256_text(normalise(body))


def rules_text(prompt_rules: str, left: Left | None = None) -> str:
    """The review rules without the blocks written for another reviewer or another model; these go to *left*."""
    others: list[str] = []

    def drop(found: re.Match[str]) -> str:
        others.append(f"{len(others) + 1}: {found[0].splitlines()[0]}")
        return ""

    def keep(found: re.Match[str]) -> str:
        models = {entry.split(":", 1)[-1].strip() for entry in found["models"].split(",")}
        return found["text"] if REVIEWER_MODEL in models else drop(found)

    text = re.sub(r"(?ms)^<!-- CODEX-ONLY-BEGIN -->\n.*?^<!-- CODEX-ONLY-END -->\n?", drop, prompt_rules)
    block = (r"^<!-- CALIBRATION model=(?P<models>\S+) BEGIN -->\n(?P<text>.*?)"
             r"^<!-- CALIBRATION model=(?P=models) END -->\n?")
    text = re.sub(block, keep, text, flags=re.MULTILINE | re.DOTALL)
    if re.search(r"(?m)^<!-- (?:CODEX-ONLY|CALIBRATION)", text):
        raise BriefError("the review rules hold a reviewer block with no matching end")
    if left:
        left.add("rules", *others)
    return text


SEVERE_SECTION = re.compile(r"(?m)^### (?:HIGH|DESIGN_CONFLICT) \([1-9]\d*\)")


def _findings(verdict: str) -> tuple[Earlier, ...]:
    found: list[Earlier] = []
    severity = ""
    judged = re.search(r"(?m)^\*\*Body SHA256:\*\*\s*`?([0-9a-f]{64})`?", verdict)
    for line in verdict.split("\n"):
        section = re.match(r"### (\w+)", line)
        if section:
            severity = section[1]
        item = re.match(r"- \[([^\]:]+)(?::(\d+)(?:-\d+)?)?\] (.+)", line)
        if item and severity in ("DESIGN_CONFLICT", "HIGH", "MEDIUM"):
            text = item[3].strip().strip("`").strip()
            name = sha256_text(f"{severity}\n{item[1]}\n{item[2] or 0}\n{len(found)}\n{text}")[:8]
            found.append(Earlier(name, severity, item[1], int(item[2] or 0), text, judged[1] if judged else ""))
    for level, count in re.findall(r"(?m)^### (DESIGN_CONFLICT|HIGH|MEDIUM) \((\d+)\)", verdict):
        read = sum(one.severity == level for one in found)
        if read != int(count):
            raise BriefError(f"the earlier verdict counts {count} {level} and {read} can be read")
    return tuple(found)


def _verdicts(comments: Sequence[Mapping[str, object]], head: str) -> Iterator[tuple[bool, bool, str]]:
    """The server's verdicts on other heads, newest first: whether it failed, whether a session gave it, its text."""
    for comment in reversed(comments):
        author, body = comment.get("user"), normalise(str(comment.get("body") or ""))
        login = author.get("login") if isinstance(author, Mapping) else None
        title = re.match(r"\s*## Agent Review \S+ (PASS|FAIL)\b", body)
        sha = re.search(r"\*\*SHA:\*\*\s*`?([0-9a-f]{40})", body)
        if login == BOT and title and sha and sha[1] != head:
            yield title[1] == "FAIL", bool(re.search(r"(?m)^\*\*Used reviewer:\*\*\s*`?session\b", body)), body


def earlier_findings(comments: Sequence[Mapping[str, object]], head: str, lent: bool = False) -> tuple[Earlier, ...]:
    """The blocking findings of the newest server verdict on another head; none when that verdict passed.

    For a *lent* review, also every HIGH or design conflict that a server reviewer ever found on another head: it
    may close one, and never unsaid.
    """
    found: dict[str, Earlier] = {}
    for at, (failed, by_session, body) in enumerate(_verdicts(comments, head)):
        if not lent:
            return _findings(body) if failed else ()
        newest = failed and at == 0
        if newest or (not by_session and SEVERE_SECTION.search(body)):
            found.update((one.id, one) for one in _findings(body) if newest or one.severity != "MEDIUM")
    return tuple(found.values())


def _pieces(line: str, room: int) -> Iterator[bytes]:
    """The line's bytes with its line end, cut between characters when it is over *room*."""
    raw, at = line.encode("utf-8", "backslashreplace"), 0
    while len(raw) - at > room:
        cut = at + room
        while raw[cut] & 0xC0 == 0x80:
            cut -= 1
        yield raw[at:cut] + b"\n"
        at = cut
    yield raw[at:] + b"\n"


def slices(kind: str, text: str, run_id: str, numbered: bool) -> list[tuple[str, bytes]]:
    """The text in fenced files of at most ``SLICE_BYTES``, cut between lines."""
    room = SLICE_BYTES - 2 * len(f"<<<BRIEF {run_id} {kind}-0000.txt\n")
    bodies, current = [], b""
    for line in visible(text).split("\n"):
        for piece in _pieces(line, LINE_BYTES):
            if current and len(current) + len(piece) > room:
                bodies.append(current)
                current = b""
            current += piece
    bodies.append(current)
    names = [f"{kind}-{number:02}.txt" for number in range(1, len(bodies) + 1)]
    if not numbered and len(bodies) == 1:
        names = [f"{kind}.txt"]
    return [(name, f"<<<BRIEF {run_id} {name}\n".encode() + body + f"BRIEF {run_id} {name}>>>\n".encode())
            for name, body in zip(names, bodies)]  # noqa: B905 -- Python 3.8, one name per body above


def _earlier_text(earlier: tuple[Earlier, ...], lent: bool) -> str:
    if not earlier:
        return "none"
    lines = [f"{one.id} {one.severity} {one.path}:{one.line} {one.text}" for one in earlier]
    if lent:
        return "\n".join(["The blocking findings of earlier reviews that a review of this head has to grade, and of "
                          "the trackers this change says it repairs (`original-`); LOW findings and proposed fixes are "
                          "not copied.", *lines])
    return "\n".join(["The blocking findings of the newest server verdict, of session reviews of this change that no "
                      "verdict shows, and of the trackers this change says it repairs (`original-`); LOW findings and "
                      "the server's proposed fixes are not copied.", *lines])


def _index(want: BriefInput, diff: PinnedDiff, files: list[tuple[str, bytes]], left: Left) -> bytes:
    changes = diff.changes
    lines = [f"Review of {want.repo} at {want.head}, merge base {want.base}, run {want.run_id}", "",
             "Files to read, in this order (name, bytes, sha256):"]
    lines += [f"{name} {len(content)} {hashlib.sha256(content).hexdigest()}" for name, content in files]
    lines += ["", f"Changed files, each one named in your coverage ({len(changes)}):"]
    lines += [visible(change.path).replace("\n", "<U+000A>") for change in changes]
    lines += ["", "Left out or shortened, with how many; the names are in the OMITTED files. Changed names are "
              "constants, config keys, functions and classes; calls are read on added Python and shell lines, not in "
              "comments.", *left.counts()]
    return ("\n".join(lines) + "\n").encode("utf-8", "backslashreplace")


def refuse_binary(diff: PinnedDiff) -> None:
    """A reviewer cannot judge a changed file that git shows as binary only."""
    unseen = [change.path for change in diff.changes if change.status != "D" and "\nBinary files " in change.diff]
    if unseen:
        raise BriefError(f"git shows no text for {len(unseen)} changed binary files: {', '.join(unseen[:5])}")


def read_material(source: Path, base: str, head: str, loads: tuple[str, ...] = (),
                  always: tuple[str, ...] = ()) -> Material:
    """What a brief takes from git; *source* is any clone that holds the objects, *loads* and *always* are the settings
    ``named_tests`` and ``always_tests``."""
    for name, value in (("base", base), ("head", head)):
        if not re.fullmatch(r"[0-9a-f]{40}", value):
            raise BriefError(f"{name} must be a full commit id; got {value!r}")
    left = Left()
    with neutral_repo(source) as repo:
        diff = pinned_diff(repo, base, head)
        refuse_binary(diff)
        python = {change.path: (blob(repo, head, change.path) or b"").decode("utf-8", "replace")
                  for change in diff.changes if change.status != "D" and change.path.endswith(".py")}
        uses, helpers = Uses(diff, left), Helpers(diff, left, python)
        for paths, content in text_files(repo, head, left=left):  # one pass over the head for both searches
            uses.look(paths, content)
            helpers.look(paths, content)
        tests = choose_tests(source, diff, loads, always)
        left.add("common", *tests.common)
        left.add("tests over", *tests.left_out)
        left.add("test not run", *tests.not_run)
        room = session_review_context.REFS_BYTES  # the helpers come first; the uses get what they leave
        bodies = helpers.text(room)
        over = max(0, len(bodies.encode("utf-8")) - session_review_reach.HELPERS_BYTES)
        return Material(diff, files_text(repo, diff, left), bodies, uses.text(room - over), tests, left)


def write_up(material: Material, want: BriefInput) -> Brief:
    """The brief from what was read; the same material and inputs always give the same bytes."""
    diff, left = material.diff, Left(material.left)
    if (diff.base, diff.head) != (want.base, want.head):
        raise BriefError("the material was read for other commits")
    if len({one.id for one in want.earlier}) != len(want.earlier):
        raise BriefError("two earlier findings have one id, so one grade would close both")
    claims = f"Claims by the author, not facts.\nTITLE: {normalise(want.title)}\n\n{normalise(want.body)}"
    files = [
        *slices("RULES", rules_text(want.prompt_rules, left) + (GRADING if want.earlier else ""), want.run_id, True),
        *slices("CLAIMS", claims, want.run_id, False),
        *slices("EARLIER", _earlier_text(want.earlier, want.lent), want.run_id, False),
        *slices("DIFF", diff_text(diff), want.run_id, True),
        *slices("FILES", material.files, want.run_id, True),
        *slices("HELPERS", material.helpers, want.run_id, True),
        *slices("REFS", material.refs, want.run_id, True),
    ]
    files += slices("OMITTED", left.text(), want.run_id, True)  # last: the rules above add to it
    index = _index(want, diff, files, left)
    if len(index) > SLICE_BYTES:
        raise BriefError(f"the change touches {len(diff.changes)} files, more than one index can list")
    return Brief((("INDEX.txt", index), *files), hashlib.sha256(index).hexdigest(), diff, body_sha256(want.body))


def build_brief(source: Path, want: BriefInput) -> Brief:
    """The brief of the change from ``want.base`` to ``want.head``."""
    return write_up(read_material(source, want.base, want.head), want)


def line_count(file: bytes) -> int:
    """The lines a Read numbers: the empty one after the last line end counts."""
    return file.count(b"\n") + 1


def received_sha256(file: bytes, start: int, lines: int) -> str:
    """The sha256 of what a Read of ``lines`` lines from line ``start`` (from 1) shows."""
    return hashlib.sha256(b"\n".join(file.split(b"\n")[start - 1:start - 1 + lines])).hexdigest()
