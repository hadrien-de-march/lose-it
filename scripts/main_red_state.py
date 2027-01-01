"""The rolling main-red issue's record and its texts.

The record (which job is red, since which commit, with which failures) lives in the issue's own body, packed in its
last HTML comment, so the workflow needs no store of its own. What a person reads is rendered from it each time.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import sys
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_red_evidence import UNREADABLE

#: main's existing red alarm label, declared in ``ci_alert_labels.py``.
LABEL = "pytest-freshness"
MARKER = "<!-- main-red-issue -->"
TITLE = "main is red: the jobs red on main now (rolling issue)"
STATE = re.compile(r"<!-- main-red-state ([A-Za-z0-9+/=]+) -->")
#: GitHub refuses an issue body or a comment over 65,536 characters.
BODY_LIMIT = 60_000
#: Failures named per job; past this they are only counted, and named by the next run of main that has room. The line
#: of a run whose log could not be read takes no place of theirs: nothing else would remember that run.
KEPT_FAILURES = 40
#: How many of them a text shows per job: the first number with which it fits :data:`BODY_LIMIT`.
SHOWN_FAILURES = (KEPT_FAILURES, 5, 1)
#: Digests kept per job of the failures only counted; past this the section cannot tell a new failure from an old one.
KEPT_COUNTED = 100
KEPT_CLEARED = 20
SHOWN_PRS = 10
#: The end of the name of a job of named test files, or of the whole-tree job that runs beside them: which part of
#: the list it runs, and the digest of its files.
NAMED_FILES = re.compile(r"\b(?:files|whole tree) \d+/\d+ \([0-9a-f]{8}\)$")
TEST_FILE = re.compile(r"((?:backend/)?tests/[^\s:]+\.py)(?:::|$)")


class StateError(ValueError):
    """The record in an issue's body cannot be read."""


@dataclass(frozen=True)
class Where:
    """A run that showed a red: its commit, and the pull requests landed since ``after``, the last commit without it."""

    sha: str
    url: str
    at: str
    prs: tuple[int, ...] = ()
    after: str = ""


@dataclass(frozen=True)
class Failure:
    text: str
    first: Where

    @property
    def key(self) -> str:
        return key_of(self.text)

    @property
    def file(self) -> str:
        """The test file the failure is in, ``""`` when it names none."""
        named = TEST_FILE.match(self.text)
        return named[1] if named else ""


@dataclass
class Entry:
    job: str
    failures: list[Failure]
    #: The newest red a green must come after, and the newest run that shows it (a merged branch's included).
    newest: Where
    still: Where
    #: How many failures are only counted, and the digests of those kept (:data:`KEPT_COUNTED`; none in an old record).
    more: int = 0
    counted: tuple[str, ...] = ()
    #: The commit of the latest failure that is only counted, while no red run of main holds it; else empty. A digest
    #: has no commit of its own, and ``newest`` cannot stand in for it: it says what main itself showed last.
    counted_at: str = ""
    #: The number of this red among those its issue recorded, from 1, kept until the section goes; 0 in an old record.
    episode: int = 0

    @property
    def named_files(self) -> bool:
        """Whether the job's name is that of one list of files, which no later run has: see ``main_red_files.py``."""
        return NAMED_FILES.search(self.job) is not None

    @property
    def complete(self) -> bool:
        """Whether every failure of the section is known, named or by its digest: only then is another one new."""
        return self.more == len(self.counted)

    @property
    def named(self) -> list[Failure]:
        return [failure for failure in self.failures if failure.text != UNREADABLE]

    @property
    def unread(self) -> list[Failure]:
        """One line for each run whose log could not be read."""
        return [failure for failure in self.failures if failure.text == UNREADABLE]

    @property
    def room(self) -> int:
        """How many more failures the section can name."""
        return max(0, KEPT_FAILURES - len(self.named))

    def name_unread(self, texts: Sequence[str], holds: Callable[[str], bool]) -> None:
        """A run of main showed ``texts``: the lines of the unread runs whose commits it ``holds`` go, the others stay.
        While the section names nothing, these failures are the same red as the first of those runs, named now."""
        if tuple(texts) in ((), (UNREADABLE,)):
            return
        over = [failure.first for failure in self.unread if holds(failure.first.sha)]
        if not over:
            return
        failures = self.named
        if not failures and not self.more:
            failures = [Failure(text, over[0]) for text in texts[:KEPT_FAILURES]]
            self.count(digest_of(key_of(text)) for text in texts[KEPT_FAILURES:])
        self.failures = [*failures, *(failure for failure in self.unread if failure.first not in over)]

    def lacks(self, text: str) -> bool:
        """Whether the section neither names nor counted this failure."""
        known = {*(failure.key for failure in self.failures), *self.counted}
        return known.isdisjoint((key_of(text), digest_of(key_of(text))))

    def shorter(self, kept: int) -> Entry:
        """At most ``kept`` failures of each run that first showed some, the others only counted, and no digest. Each
        commit keeps a failure: a green must hold them all before it ends the section."""
        by_run: dict[Where, list[Failure]] = {}
        for failure in self.failures:
            by_run.setdefault(failure.first, []).append(failure)
        failures = [failure for group in by_run.values() for failure in group[:kept]]
        return replace(self, failures=failures, more=self.more + len(self.failures) - len(failures), counted=())

    @property
    def brought(self) -> set[str]:
        """The commits a red run of main must hold before it says anything about the failures only counted."""
        return {self.still.sha, self.counted_at or self.still.sha}

    def count(self, digests: Iterable[str], lost: int | None = None) -> None:
        """These, and no others, are the failures only counted. With ``lost``, about how many there are when some have
        no digest left: the section then stays incomplete, so that none of those is told as new later. It is left one
        digest short for that, never given a failure more: ``digests`` may hold every one of those ``lost``."""
        every = tuple(dict.fromkeys(digests))
        self.more = len(every) if lost is None else max(lost, len(every), 1)
        self.counted = every[:KEPT_COUNTED if lost is None else min(KEPT_COUNTED, self.more - 1)]

    def unread_too(self, place: Where) -> None:
        """One more merged branch's run whose log could not be read: it keeps a line of its own, beside named failures
        and other unread runs, until its log is read or a run of main that holds its commit names the red. Past
        :data:`KEPT_FAILURES` too: dropped, its commit would be forgotten and an earlier green would end the red."""
        urls = {failure.first.url for failure in self.failures if failure.text == UNREADABLE}
        if place.url not in urls:
            self.failures.append(Failure(UNREADABLE, place))

    def read_again(self, url: str, fresh: bool) -> bool:
        """The log of the run at ``url`` can be read now, with a ``fresh`` failure or none: its own unread line goes, no
        other run's. True when nothing is left to say: each failure is told elsewhere, and no later run needs the
        section (read at first, that log would have opened none)."""
        kept = [failure for failure in self.failures if failure.text != UNREADABLE or failure.first.url != url]
        if not kept and not fresh:
            return self.newest.url == url and not self.more
        self.failures = kept
        if self.newest.url == url and kept and all(failure.text == UNREADABLE for failure in kept):
            self.newest = max((failure.first for failure in kept), key=lambda first: first.at)
        return False

    @property
    def shas(self) -> set[str]:
        """Every commit a green run must contain before it says anything about this red."""
        return {self.newest.sha, self.counted_at or self.newest.sha, *(failure.first.sha for failure in self.failures)}


@dataclass(frozen=True)
class Cleared:
    """Failures that ended at a run of main: all of the job's (``whole``, it was green) or some of them. One that was
    only counted has its digest in ``keys``. ``note`` says what ended them when it was no run of the job itself."""

    job: str
    keys: tuple[str, ...]
    sha: str
    url: str
    at: str
    whole: bool = True
    note: str = ""


@dataclass
class Ledger:
    entries: dict[str, Entry] = field(default_factory=dict)
    cleared: list[Cleared] = field(default_factory=list)
    #: How many reds this issue recorded, ended ones included.
    episodes: int = 0

    def open(self, entry: Entry) -> Entry:
        """Record a job that turned red, as a red of its own."""
        self.episodes += 1
        entry.episode = self.episodes
        self.entries[entry.job] = entry
        return entry

    def remember(self, item: Cleared) -> None:
        self.cleared = [item, *self.cleared][:KEPT_CLEARED]

    def retire(self, judged: tuple[str, ...]) -> list[str]:
        """Take out, and name, the red jobs that start with none of ``judged``: no run can end their red any more."""
        gone = [job for job in self.entries if not job.startswith(judged)]
        for job in gone:
            del self.entries[job]
        return gone


def key_of(text: str) -> str:
    """Two failures are the same red when their keys are; a fallback line's numbers (counts, seconds) do not count."""
    return re.sub(r"\d+", "#", text) if text.startswith("step ") else text


def digest_of(key: str) -> str:
    """What a section keeps of a failure it only counts."""
    return hashlib.sha256(key.encode()).hexdigest()[:8]


def _where(raw: Mapping[str, object]) -> Where:
    prs = raw["prs"]
    if not isinstance(prs, list):
        raise TypeError(f"`prs` is {prs!r}")
    return Where(str(raw["sha"]), str(raw["url"]), str(raw["at"]), tuple(int(number) for number in prs),
                 str(raw["after"]))


def _entry(raw: Mapping[str, object]) -> Entry:
    failures, newest, still = raw["failures"], raw["newest"], raw["still"]
    if not isinstance(failures, list) or not isinstance(newest, dict) or not isinstance(still, dict):
        raise TypeError(f"entry {raw.get('job')!r} is malformed")
    counted = raw.get("counted", [])
    if not isinstance(counted, list):
        raise TypeError(f"entry {raw.get('job')!r}: `counted` is {counted!r}, not a list")
    return Entry(str(raw["job"]), [Failure(str(item["text"]), _where(item["first"])) for item in failures],
                 _where(newest), _where(still), int(str(raw["more"])), tuple(str(item) for item in counted),
                 str(raw.get("counted_at", "")), int(str(raw.get("episode", 0))))  # both absent in an older record


def _whole(raw: Mapping[str, object]) -> bool:
    """Absent in a record written before the field existed, when only whole jobs were kept."""
    whole = raw.get("whole", True)
    if not isinstance(whole, bool):
        raise TypeError(f"cleared job {raw.get('job')!r}: `whole` is {whole!r}, not a boolean")
    return whole


def pack(ledger: Ledger) -> str:
    text = json.dumps({"entries": [asdict(entry) for entry in ledger.entries.values()],
                       "cleared": [asdict(item) for item in ledger.cleared],
                       "episodes": ledger.episodes}, sort_keys=True)
    return f"<!-- main-red-state {base64.b64encode(zlib.compress(text.encode(), 9)).decode()} -->"


def unpack(body: str) -> Ledger:
    found = STATE.search(body)
    if found is None:
        raise StateError("the body has no main-red-state comment")
    try:
        raw = json.loads(zlib.decompress(base64.b64decode(found.group(1), validate=True)))
        entries = [_entry(item) for item in raw["entries"]]
        cleared = [Cleared(str(item["job"]), tuple(str(key) for key in item["keys"]), str(item["sha"]),
                           str(item["url"]), str(item["at"]), _whole(item), str(item.get("note", "")))
                   for item in raw["cleared"]]
        episodes = int(str(raw.get("episodes", 0)))  # absent in an older record
    except (binascii.Error, zlib.error, ValueError, KeyError, TypeError) as exc:
        raise StateError(f"its main-red-state comment is unreadable: {type(exc).__name__}: {exc}") from exc
    return Ledger({entry.job: entry for entry in entries}, cleared, episodes)


@dataclass(frozen=True)
class Texts:
    """The rendered texts, times in one zone."""

    zone: str

    def when(self, stamp: str) -> str:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(ZoneInfo(self.zone))
        return f"{moment:%d %b %Y %H:%M} ({self.zone})"

    def place(self, where: Where) -> str:
        run = f"`{where.sha[:9]}`, [run]({where.url}) of {self.when(where.at)}"
        if len(where.prs) == 1:
            return f"#{where.prs[0]} ({run})"
        if where.prs:
            listed = ", ".join(f"#{number}" for number in where.prs[:SHOWN_PRS])
            extra = len(where.prs) - SHOWN_PRS
            return (f"one of {listed}{f' and {extra} more' if extra > 0 else ''}, landed after "
                    f"`{where.after[:9]}` ({run})")
        return f"a merge not identified ({run})"

    def failure_lines(self, failures: Sequence[Failure]) -> list[str]:
        """The failures, grouped under the first merge that shows them."""
        groups: dict[Where, list[str]] = {}
        for failure in failures:
            groups.setdefault(failure.first, []).append(failure.text.replace("`", "'"))
        return [line for where, texts in groups.items()
                for line in (f"- first shown by {self.place(where)}:", *(f"  - `{text}`" for text in texts))]

    def section(self, entry: Entry, shown: int) -> list[str]:
        listed = [*entry.named[:shown], *entry.unread[:shown]]
        hidden = entry.more + len(entry.failures) - len(listed)
        lines = [f"### {entry.job}", *self.failure_lines(listed)]
        if hidden:
            lines.append(f"- and {hidden} more failure(s): its run lists them all")
        if entry.newest.prs:
            lines.append("- seen on that pull request's branch only: `main` has not run this job since the merge")
        if entry.named_files:
            lines.append("- a job of named test files: it leaves once a later run of `main` ran them green, in any job")
        return [*lines, f"- still red: `{entry.still.sha[:9]}`, [run]({entry.still.url}) of "
                        f"{self.when(entry.still.at)}", ""]

    def body(self, ledger: Ledger) -> str:
        """The most that fits: fewer failures shown first, then no digests (a section without them stays quiet), then
        fewer failures on record."""
        bare = [replace(ledger, entries={job: entry.shorter(kept) for job, entry in ledger.entries.items()})
                for kept in SHOWN_FAILURES]
        for record, shown in (*((ledger, shown) for shown in SHOWN_FAILURES), *((short, 1) for short in bare)):
            text = "\n".join(self._lines(record, shown))
            if len(text) <= BODY_LIMIT:
                return text
        return f"{MARKER}\nToo many red jobs to list ({len(ledger.entries)}): read main's runs.\n{pack(bare[-1])}"

    def _lines(self, ledger: Ledger, shown: int) -> list[str]:
        entries = [ledger.entries[job] for job in sorted(ledger.entries)]
        lines = [MARKER, f"**{len(entries)} job(s) red on `main`.** A job leaves this list at a green run of it on "
                 "`main` on a commit that contains its red. The issue then closes itself; a later red opens a new one.",
                 "", *(line for entry in entries for line in self.section(entry, shown))]
        if ledger.cleared:
            lines += ["### Cleared", *(f"- {self.cleared_line(item)}" for item in ledger.cleared), ""]
        return [*lines, pack(ledger)]

    def cleared_line(self, item: Cleared) -> str:
        what = item.note or ("green" if item.whole else f"{len(item.keys)} failure(s) gone")
        what += "" if item.whole else ", others still red,"
        return f"{item.job}: {what} on `{item.sha[:9]}`, [run]({item.url}) of {self.when(item.at)}"

    def news_lines(self, failures: Sequence[Failure], shown: int) -> list[str]:
        """One job's part of a comment. Several steps of one run can each bring new failures, so the limit is here."""
        more = ["- and more: the open issue counts them"] if len(failures) > shown else []
        return [*self.failure_lines(failures[:shown]), *more, ""]

    @staticmethod
    def fitted(render: Callable[[int], Sequence[str]]) -> str:
        """The comment with as many failures per job as GitHub takes, else its start. GitHub refuses a longer one, and
        the update stops there: the issue of a merge that broke every shard was never opened."""
        text = ""
        for shown in SHOWN_FAILURES:
            text = "\n".join(render(shown)).strip()
            if len(text) <= BODY_LIMIT:
                return text
        return f"{text[:BODY_LIMIT].rpartition(chr(10))[0]}\n\nThis comment is cut here: main's runs show the rest."

    def news(self, news: Mapping[str, Sequence[Failure]], cleared: Sequence[Cleared],
             retired: Sequence[str] = ()) -> str:
        """The comment that notifies: every failure new since the last one, every job cleared or judged no more."""
        return self.fitted(lambda shown: self._news(news, cleared, retired, shown))

    def _news(self, news: Mapping[str, Sequence[Failure]], cleared: Sequence[Cleared], retired: Sequence[str],
              shown: int) -> list[str]:
        lines: list[str] = []
        for job, failures in news.items():
            lines += [f"**New red on `main`: {job}**", *self.news_lines(failures, shown)]
        green = [f"- {self.cleared_line(item)}" for item in cleared]
        if green:
            lines += ["**Green again on `main`:**", *green, ""]
        if retired:
            lines += ["**No longer judged** (they left `main_red.judged` while red, and no green run ended them):",
                      *(f"- {job}" for job in retired)]
        return lines

    def for_pr(self, news: Mapping[str, Sequence[Failure]]) -> str:
        """What the pull request that first shows a red reads."""
        head = ["**`main` is red, and this pull request is the first merge that shows it.** The open issue "
                f"\"{TITLE}\" follows it until a green run on `main`.", ""]
        return self.fitted(lambda shown: [*head, *(
            line for job, failures in news.items() for line in (f"**{job}**", *self.news_lines(failures, shown)))])
