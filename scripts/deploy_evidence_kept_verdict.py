"""One GREEN shard verdict per commit, kept on this machine and used again without a new walk.

The shard walk is the gate's expensive part: every start of one deploy, and every poll before a release, read the same
listings, jobs, compares and trees of the same commit again.

WHAT IS KEPT. The gate's own ``shards`` block when it is SATISFIED, with the runs the walk went through. ONLY that
block: the exact-SHA quality, the by-hand statuses and the rule state are read live on every pass, before and after it.

WHAT IT ANSWERS. Its key (:func:`question_of`) is everything the walk was computed from on this side: the commit, every
setting of ``deploy_evidence_config.json`` (the repository and the partition paths among them), the bytes of every
script and JSON file beside this one (the gate's rules and the partition's code), whether this checkout is the commit's
clean tree (the assignment fence asks it), the agent-pytest switch and the Python version. A change of any of them is
another question, so the old verdict is not found. A pass whose scripts changed on disk after it loaded them
(:data:`RULES_AT_START`) neither uses nor keeps a verdict: it still walks by the old ones.

WHEN IT IS VOID. At the first of ``kept_verdict_minutes`` after its walk started and the moment one of its proofs
leaves the proof window (:func:`proofs_end`); and whenever ``deploy_evidence_recheck`` finds, at the reuse itself, that
a run behind it was re-run, changed or deleted, or that a new run could count. That check can pause for minutes, so
after it the question, the stored entry and the clock are read once more: any change is a walk. So is a check that
cannot be read.

WHAT IS NEVER KEPT. A MISSING, an UNKNOWN, a green in which an agent-pytest run took part (on the commit, or as credit
for an ancestor's diff): its evidence is an artifact this module does not check again; and a green beside a run on the
commit or an ancestor that has not ended, since its shards can turn red while the run looks the same.

WHOSE GREEN IT IS. Only that of the walk that began last. Each question has one place in the store. Before its first
read a walk moves away the folder that stands there and puts a new one of its own in its place, then writes its green
through the handle of that folder. A walk that began before still holds the moved folder, where no pass looks. So no
lock and no start time is needed, and a folder never has two writers. A walk that ends MISSING moves away whatever
stands there; one that ends UNKNOWN, is stopped, or may not keep its green leaves its own folder empty. Only a store
that refuses the rename keeps an older green; the message names it.

Each entry is sealed and replaced whole. One that cannot be read back exactly is named on stderr and not used.
``HSTACK_DEPLOY_EVIDENCE_VERDICT=fresh`` (any value but an empty one) walks whatever is kept.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_agent_pytest import SWITCH_VAR  # noqa: E402
from deploy_evidence_agent_pytest import enabled as agent_pytest_enabled  # noqa: E402
from deploy_evidence_ancestor import ShardJob  # noqa: E402
from deploy_evidence_api import EvidenceUnavailableError  # noqa: E402
from deploy_evidence_attest import seal  # noqa: E402
from deploy_evidence_config import EvidenceConfig  # noqa: E402
from deploy_evidence_partition import checkout_reason  # noqa: E402
from deploy_evidence_recheck import Walked, difference, unfinished  # noqa: E402
from deploy_evidence_turn import deploy_turn  # noqa: E402
from deploy_evidence_walk import ReadLog, tracking  # noqa: E402

SCRIPTS = Path(__file__).resolve().parent
#: The folder, under the gate's ``state_dir``, that holds one folder per question.
VERDICTS_DIR_NAME = "deploy-evidence-verdicts"
VERDICT_NAME = "verdict.json"
#: The ending of a folder that was moved away; the next walk that ends deletes it.
GONE = ".gone"
FRESH_VAR = "HSTACK_DEPLOY_EVIDENCE_VERDICT"
GREEN = "SATISFIED"
#: How far before the walk's start (this machine's clock) the agent-pytest runs of a recheck begin (GitHub's clock).
CLOCK_MARGIN = timedelta(hours=1)
#: Folders this old are deleted: no green is used past ``kept_verdict_minutes``.
PRUNE_AFTER_SECONDS = 7 * 86400

Block = dict[str, object]


def utc_now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return f"{moment:%Y-%m-%dT%H:%M:%SZ}"


def rules_digest(folder: Path) -> str:
    """The bytes of every script and JSON file of ``folder``: no import is followed, so none can be missed. A folder
    that cannot be listed is an ``OSError``, where ``glob`` would find nothing."""
    digest = hashlib.sha256()
    for file in sorted(path for path in folder.iterdir() if path.suffix in (".py", ".json")):
        digest.update(f"{file.name}\0{hashlib.sha256(file.read_bytes()).hexdigest()}\n".encode())
    return digest.hexdigest()


def rules_at_start(folder: Path) -> str:
    """:func:`rules_digest`, or ``""``, which equals no digest, when one cannot be read: the gate still walks."""
    try:
        return rules_digest(folder)
    except OSError as exc:
        print(f"deploy-evidence: kept verdicts are off in this pass, its rules cannot be read: {exc}", file=sys.stderr)
        return ""


#: The rules as this process loaded them. A pass can wait minutes for quality before it asks for a kept verdict.
RULES_AT_START = rules_at_start(SCRIPTS)


def question_of(config: EvidenceConfig, sha: str) -> dict[str, str]:
    """Everything on this side the walk is computed from (see the module docstring)."""
    return {"sha": sha, "settings": json.dumps(asdict(config), sort_keys=True), "rules": rules_digest(SCRIPTS),
            "checkout": checkout_reason(SCRIPTS.parent, sha) or "the commit's clean tree",
            SWITCH_VAR: str(agent_pytest_enabled()), "python": platform.python_version()}


def proofs_end(jobs: Iterable[ShardJob], ttl_hours: int) -> datetime | None:
    """When the first run behind the verdict leaves the window: a walk skips a run created before it, whatever its
    jobs ended."""
    created = [job.run_created_at for job in jobs if job.complete or (job.counts and job.conclusion == "success")]
    return min(created) + timedelta(hours=ttl_hours) if created else None


def _take_place(home: Path) -> int:
    """Put a new folder at ``home`` and return its handle. Of two walks at the same moment the last rename wins: it
    replaces an empty folder, and is refused by one that already holds an entry."""
    _move_away(home)
    mine = home.with_name(f"{home.name}.{uuid4().hex}")
    mine.mkdir(parents=True)
    claim = None
    try:
        claim = os.open(mine, os.O_RDONLY | os.O_DIRECTORY)
        mine.rename(home)
        return claim
    except BaseException:
        if claim is not None:
            os.close(claim)
        try:
            mine.rmdir()
        except OSError as exc:
            print(f"deploy-evidence: the unused folder {mine} could not be deleted: {exc}", file=sys.stderr)
        raise


@contextmanager
def _opened(home: Path | None) -> Iterator[int | None]:
    """This walk's own folder in the question's place, held open while it runs; ``None``: this walk keeps nothing."""
    claim: int | None = None
    if home is not None:
        try:
            claim = _take_place(home)
        except OSError as exc:
            print(f"deploy-evidence: this walk keeps no verdict, it cannot take {home}: {exc}", file=sys.stderr)
    try:
        yield claim
    finally:
        if claim is not None:
            os.close(claim)


def _write_into(claim: int, text: str) -> None:
    """Replace the entry in the folder ``claim``, wherever that folder is by now."""
    temp = f"{os.getpid()}.tmp"
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644, dir_fd=claim), "w", encoding="utf-8") as file:
        file.write(text)
    os.replace(temp, VERDICT_NAME, src_dir_fd=claim, dst_dir_fd=claim)


def _move_away(home: Path) -> None:
    """End the green in ``home`` and those of every walk that has it open."""
    try:
        home.rename(home.with_name(f"{home.name}.{uuid4().hex}{GONE}"))
    except FileNotFoundError:  # no green, and no walk that could still write one where a pass looks
        pass


def _prune(folder: Path) -> None:
    """Delete what was moved away and what is old. What cannot be listed or deleted is named, nothing more."""
    cutoff = time.time() - PRUNE_AFTER_SECONDS
    try:
        found = [path for path in folder.iterdir() if path.is_dir() or path.suffix in (".json", ".tmp")]
    except OSError as exc:
        print(f"deploy-evidence: old kept verdicts stay, {folder} cannot be listed: {exc}", file=sys.stderr)
        return
    for path in found:
        try:
            if path.suffix != GONE and path.stat().st_mtime >= cutoff:
                continue
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:  # another pass cleans up too
            continue
        except OSError as exc:
            print(f"deploy-evidence: the old kept verdict {path} could not be deleted: {exc}", file=sys.stderr)


@dataclass(frozen=True)
class Entry:
    """What the store holds for one question: the green ``block`` of a walk, and the runs it went through."""

    started_at: datetime
    expires_at: datetime
    block: Block
    walked: Walked


def _decoded(text: str, question: dict[str, str]) -> Entry:
    """The entry in ``text``; ``ValueError``, ``KeyError`` or ``TypeError`` when it is not exactly what was written."""
    raw = json.loads(text)
    if not isinstance(raw, dict) or raw.get("sha256") != seal(raw):
        raise ValueError("its seal does not verify")
    if raw["question"] != question:
        raise ValueError("it answers another question")
    if raw["block"]["verdict"] != GREEN:
        raise ValueError(f"it holds {raw['block']['verdict']!r}")
    return Entry(datetime.fromisoformat(raw["started_at"]), datetime.fromisoformat(raw["expires_at"]), raw["block"],
                 Walked(**raw["walked"]))


def _outside(entry: Entry) -> str:
    now = utc_now()
    if entry.started_at <= now < entry.expires_at:
        return ""
    return f"it holds from {_stamp(entry.started_at)} to {_stamp(entry.expires_at)}, and it is {_stamp(now)}"


def _encoded(entry: Entry, question: dict[str, str]) -> str:
    """The sealed text :func:`_decoded` reads back."""
    record: Block = {"question": question, "started_at": entry.started_at.isoformat(), "block": entry.block,
                     "expires_at": entry.expires_at.isoformat(), "walked": asdict(entry.walked)}
    return json.dumps({**record, "sha256": seal(record)}, sort_keys=True)


class KeptVerdict:
    """The store's answer to one question, and what one gate pass does with it."""

    def __init__(self, config: EvidenceConfig, sha: str) -> None:
        self.config, self.sha = config, sha
        self.question = question_of(config, sha)
        if self.question["rules"] != RULES_AT_START:
            raise ValueError("a script or JSON file beside the gate changed after this pass loaded it")
        self.key = hashlib.sha256(json.dumps(self.question, sort_keys=True).encode()).hexdigest()
        self.folder = config.state_path / VERDICTS_DIR_NAME
        self.home = self.folder / f"{sha}-{self.key[:16]}"
        self.path = self.home / VERDICT_NAME

    def _say(self, message: str) -> None:
        print(f"deploy-evidence: kept verdict of {self.sha[:12]}: {message}", file=sys.stderr)

    def _load(self) -> Entry | None:
        try:
            return _decoded(self.path.read_text(encoding="utf-8"), self.question)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self._say(f"{self.path} is not used ({type(exc).__name__}: {exc})")
            return None

    def reuse(self) -> Block | None:
        """The kept green block when nothing voids it now, saying so; ``None``: walk."""
        if self.config.kept_verdict_minutes == 0:
            return None
        if os.environ.get(FRESH_VAR):
            self._say(f"{FRESH_VAR} is set: the shards are walked")
            return None
        entry = self._load()
        if entry is None:
            self._say("none: the shards are walked")
            return None
        if void := self._void(entry, entry.walked):
            self._say(f"void, the shards are walked: {void}")
            return None
        times = {"read_at": _stamp(entry.started_at), "expires_at": _stamp(entry.expires_at),
                 "rechecked_at": _stamp(utc_now())}
        self._say(f"used again: walked at {times['read_at']}, no run behind it changed, "
                  f"expires at {times['expires_at']}")
        return {**entry.block, "message": f"{entry.block.get('message')}; kept verdict, walked at {times['read_at']}",
                "reused": times}

    def _void(self, entry: Entry, walked: Walked) -> str:
        """Why ``entry`` may not be used, or ``""``. The network reads can wait minutes for a deploy, so what they
        cannot see is read after them: the question, what the store holds by now, and last the clock."""
        try:
            if found := _outside(entry) or difference(self.config, self.sha, walked):
                return found
            if question_of(self.config, self.sha) != self.question:
                return "the settings, the rules or the checkout changed while it was checked again"
        except (EvidenceUnavailableError, OSError, ValueError) as exc:
            return f"whether it still holds could not be read: {exc}"
        if self._load() != entry:
            return "another walk replaced or removed it while it was checked again"
        return _outside(entry)

    def record(self, verdict: str, block: Block, log: ReadLog, started: datetime, claim: int | None) -> None:
        """Keep the walk's green verdict when it may be; a MISSING ends whatever stands in its place. After an
        UNKNOWN only the clean-up is left to do: the green kept before ended when the walk began."""
        if self.config.kept_verdict_minutes == 0:
            return
        if verdict not in (GREEN, "UNKNOWN"):
            try:
                _move_away(self.home)
                self._say("this walk ended MISSING, no green is kept")
            except OSError as exc:
                self._say(f"this walk ended MISSING, but a green in {self.home} may be used again, it cannot be moved: "
                          f"{exc}")
        elif verdict == GREEN and claim is not None:
            try:
                entry = self._entry(block, log, started)
                self._say(self._keep(entry, claim) if isinstance(entry, Entry) else f"not kept: {entry}")
            except (OSError, ValueError) as exc:  # the verdict stands; only its reuse is lost
                self._say(f"not kept ({type(exc).__name__}: {exc})")
        _prune(self.folder)

    def _entry(self, block: Block, log: ReadLog, started: datetime) -> Entry | str:
        """The entry of a green walk, or why it may not be kept."""
        if not log.shards_alone or log.named:
            return "an agent-pytest run took part in it, or tests this commit"
        end = proofs_end(log.jobs, self.config.proof_ttl_hours)
        if end is None or not log.listed:
            return "the walk names no run it rests on"
        if question_of(self.config, self.sha) != self.question:
            return "the settings, the rules or the checkout changed while it was walked"
        try:
            if live := unfinished(self.config, self.sha, log.listed):
                return live
        except EvidenceUnavailableError as exc:
            return f"whether a run that has not ended is on an ancestor could not be read: {exc}"
        window = started - timedelta(hours=self.config.proof_ttl_hours)
        sources = (self.config.producer_workflow, *(workflow for workflow, _job in self.config.shard_callers))
        return Entry(started, min(end, started + timedelta(minutes=self.config.kept_verdict_minutes)), block,
                     Walked({workflow: log.listed.get(workflow, []) for workflow in sources}, _stamp(window),
                            _stamp(started - CLOCK_MARGIN)))

    def _keep(self, entry: Entry, claim: int) -> str:
        """Write ``entry`` into this walk's own folder; what was done. The look before it only chooses the message: a
        folder moved after it takes the entry along."""
        if not self.home.exists() or not os.path.samestat(os.fstat(claim), self.home.stat()):
            return "not kept: a walk that began later, or one that ended MISSING, took its place"
        _write_into(claim, _encoded(entry, self.question))
        return f"kept, expires at {_stamp(entry.expires_at)}"


def answered(config: EvidenceConfig, sha: str, walk: Callable[[], tuple[str, Block]]) -> tuple[str, Block]:
    """The gate's shard verdict: the kept green one when it still holds, else ``walk()`` in this walk's turn."""
    if not config.shard_lanes:
        return walk()
    try:
        kept = KeptVerdict(config, sha)
    except (OSError, ValueError) as exc:
        print(f"deploy-evidence: kept verdict of {sha[:12]}: not asked ({type(exc).__name__}: {exc})", file=sys.stderr)
        with deploy_turn(config, sha):
            return walk()
    if (block := kept.reuse()) is not None:
        return GREEN, block
    with deploy_turn(config, kept.key) as waited:
        if waited and (block := kept.reuse()) is not None:
            return GREEN, block
        with _opened(None if config.kept_verdict_minutes == 0 else kept.home) as claim:
            started = utc_now()
            with tracking() as log:
                verdict, block = walk()
            kept.record(verdict, block, log, started, claim)
        return verdict, block
