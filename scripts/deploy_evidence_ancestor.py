"""When an ANCESTOR's full run may stand in for the release SHA (hstack#6236).

A shard proof that ran on an older commit says nothing about the commits merged since: v0.15.60 was tagged
on a proof 16 h and 20+ merges old, and a full run on the tag failed in 9 shards. So a proof from a run whose
head is not the release SHA counts only when the diff ``<head>..<sha>`` touches nothing but exempt paths
(changelog fragments, :data:`EXEMPT_PREFIXES`; :func:`covered_changes`); otherwise its jobs are kept as
REJECTED evidence (:func:`rejection`), which names the ancestor and the files, and the gate reports MISSING
until a full run on the release SHA exists.

The compare API call is the one :func:`compare` already makes for "does the target contain this head"; its
``files`` list answers the diff, so no second read is made. GitHub lists at most :data:`COMPARE_FILE_CAP`
files: a list that long may be cut, so it is read as touching the suite (never as exempt-only).
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Protocol, TypeVar

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_api import EvidenceUnavailableError, as_list, as_mapping, field_int, field_text, gh_api  # noqa: E402
from deploy_evidence_config import EvidenceConfig  # noqa: E402

#: The ONLY paths that cannot change what a test sees. Every other changed path voids an ancestor's proof: which
#: files the suite reads (a seed ``.sql``, a fixture, a data file) belongs to the consumer, so it is never guessed
#: (hstack#6267, TVM#381). A fixed default, not config: widening it is a reviewed change to this file.
EXEMPT_PREFIXES = ("changelog.d/",)
EXEMPT_FILES = ("CHANGELOG.md",)
#: GitHub's compare endpoint lists at most this many files.
COMPARE_FILE_CAP = 300
CompareCache = dict[str, dict[str, object]]
#: ``credit(ancestor, changed)``: ``""`` when other evidence on the target covers ``changed``, else why
#: not (``deploy_evidence_agent_pytest.Credit``, qtp-reference-2026-12/b8b).
AncestorCredit = Callable[[str, tuple[str, ...]], str]
#: The name of the diagnostic row :func:`fenced_row` builds: never a shard's.
FENCED_RUN = "<full run refused by the partition fence>"
_RED = frozenset({"failure", "timed_out"})
_CONTAINED = frozenset({"ahead", "identical"})


def compare(config: EvidenceConfig, head: str, sha: str, cache: CompareCache) -> dict[str, object]:
    """The compare body of ``head...sha``, read once per head."""
    if head not in cache:
        path = f"repos/{config.repo}/compare/{head}...{sha}"
        cache[head] = as_mapping(gh_api(path, login=config.github_login), path)
    return cache[head]


def contains(config: EvidenceConfig, head: str, sha: str, cache: CompareCache) -> bool:
    """Whether ``sha`` contains ``head`` (GitHub's compare: ``ahead`` or ``identical``)."""
    body = compare(config, head, sha, cache)
    return field_text(body, "status", f"compare {head}...{sha}") in _CONTAINED


def newest_tip(config: EvidenceConfig, sha: str) -> str:
    """The live tip of ``branch`` when it contains ``sha``, else ``sha`` (a branch read that lags the push, or a
    force push). The two SHAs are compared with each other, never with the moving branch, so a stale read
    answers ``sha`` itself, never an older commit."""
    path = f"repos/{config.repo}/branches/{config.branch}"
    commit = as_mapping(as_mapping(gh_api(path, login=config.github_login), path).get("commit"), f"{path} .commit")
    tip = str(field_text(commit, "sha", f"{path} .commit"))
    if tip == sha:
        return sha
    if not contains(config, sha, tip, {}):
        print(f"ensure-exact-quality: the tip read for {config.branch} of {config.repo} is {tip}, which does not contain "
              f"the pushed {sha} (a late branch read, or a force push); checking {sha}", file=sys.stderr)
        return sha
    print(f"ensure-exact-quality: {sha} is no longer the tip of {config.branch}; checking {tip}, which contains it",
          file=sys.stderr)
    return tip


def covered_changes(head: str, sha: str, body: dict[str, object]) -> tuple[str, ...]:
    """The files of ``head..sha`` the suite may read: every changed path but the exempt ones (changelog
    fragments); empty when ``head`` is ``sha`` or the diff is exempt-only."""
    if head == sha:
        return ()
    where = f"compare {head}...{sha}"
    files = as_list(body.get("files"), f"{where}: 'files'") if "files" in body else None
    if files is None:
        raise EvidenceUnavailableError(f"{where}: the answer lists no 'files', so the diff cannot be judged")
    names: list[str] = []
    for entry in files:
        item = as_mapping(entry, f"{where}: a file entry")
        names.append(str(field_text(item, "filename", where)))
        previous = field_text(item, "previous_filename", where, optional=True)
        if previous:
            names.append(str(previous))
    covered = {name for name in names if not _is_exempt(name)}
    if not covered and len(files) >= COMPARE_FILE_CAP:
        return (f"<{len(files)} files: the compare list is at GitHub's cap and may be cut>",)
    return tuple(sorted(covered))


def capped(body: dict[str, object]) -> str:
    """Why no credit may lift a rejection: the compare list is at GitHub's cap, so changed paths may be missing."""
    files = body.get("files")
    if isinstance(files, list) and len(files) >= COMPARE_FILE_CAP:
        return (f"no credit: the compare list holds {len(files)} files, GitHub's cap of {COMPARE_FILE_CAP}, so "
                "it may be cut and the paths left out are unknown")
    return ""


def _is_exempt(name: str) -> bool:
    return name.startswith(EXEMPT_PREFIXES) or name in EXEMPT_FILES


def rejection(head: str, sha: str, changed: tuple[str, ...]) -> str:
    """Why an ancestor's run no longer proves ``sha``: names the ancestor, the target and what voided it."""
    shown = ", ".join(changed[:3]) + (f" and {len(changed) - 3} more" if len(changed) > 3 else "")
    return f"the full run on ancestor {head} is rejected: {head[:12]}..{sha[:12]} touches {shown}"


def ancestor_rejection(config: EvidenceConfig, head: str, sha: str, cache: CompareCache) -> str:
    """The reason a run on ``head`` cannot prove ``sha``, or ``""`` when its diff touches nothing covered."""
    changed = covered_changes(head, sha, compare(config, head, sha, cache))
    return rejection(head, sha, changed) if changed else ""


class _Job(Protocol):
    """What this module reads of a shard job (:class:`ShardJob` is the one implementation)."""

    @property
    def name(self) -> str: ...
    @property
    def run_id(self) -> int: ...
    @property
    def complete(self) -> bool: ...
    @property
    def other_set(self) -> bool: ...
    @property
    def conclusion(self) -> str | None: ...
    @property
    def url(self) -> str: ...
    @property
    def head_sha(self) -> str: ...
    @property
    def stale(self) -> str: ...
    @property
    def covered_diff(self) -> bool: ...

    def rejected(self: _J, note: str, *, covered: bool) -> _J: ...


_J = TypeVar("_J", bound=_Job)


@dataclass(frozen=True)
class ShardJob:
    """One shard-lane job of one producer run whose head the target contains."""

    name: str
    run_id: int
    #: The run ran the WHOLE matrix (see the module docstring).
    complete: bool
    run_created_at: datetime
    conclusion: str | None
    completed_at: datetime | None
    url: str
    #: The digest the job recorded, if any, and False when its run's other partition code assigned it otherwise.
    assignment: str | None = None
    counts: bool = True
    #: The run's head, and why an ancestor's run was rejected (hstack#6236).
    head_sha: str = ""
    stale: str = ""
    covered_diff: bool = False
    #: The run ran its whole matrix, but over another set of shards than the target's (a re-partition since).
    other_set: bool = False

    def rejected(self, note: str, *, covered: bool) -> ShardJob:
        return replace(self, counts=False, stale=note, covered_diff=covered)


def fenced_note(config: EvidenceConfig, head: str, sha: str, cache: CompareCache) -> str:
    """Why a full run on ``head`` that the partition fence refused proves nothing (hstack#6890). A diagnostic only: an
    unreadable diff is named in the note and never changes the verdict."""
    try:
        note = ancestor_rejection(config, head, sha, cache)
    except EvidenceUnavailableError as exc:
        note = f"the full run on ancestor {head} is rejected (its diff is unreadable: {exc})"
    return f"{note or f'the full run on ancestor {head} is rejected'}; it ran under another partition contract"


def fenced_row(config: EvidenceConfig, run: dict[str, object], sha: str, cache: CompareCache, *,
               named: bool = False) -> ShardJob:
    """A row that only names ``run`` in a MISSING message: not complete, not counted, no conclusion, so it can neither
    define the shard set nor prove a shard, and it never reaches :func:`apply` (no credit can lift it). ``named``: the
    run tested ``sha`` itself, dispatched from another head, which is then no ancestor to compare."""
    head = str(field_text(run, "head_sha", "a producer run"))
    created = datetime.fromisoformat(str(field_text(run, "created_at", "a producer run")).replace("Z", "+00:00"))
    run_id = field_int(run, "id", "a producer run")
    note = (f"the full run dispatched for {sha} from {head} is rejected; it ran under another partition contract"
            if named else fenced_note(config, head, sha, cache))
    return ShardJob(FENCED_RUN, run_id, False, created, None, None, "", counts=False, head_sha=head,
                    stale=f"run {run_id}: {note}", covered_diff=True)


def apply(  # noqa: UP047 (a 3.12-only type-parameter list would break the group on older hosts)
    config: EvidenceConfig, found: list[_J], sha: str, cache: CompareCache, red: set[str],
    credit: AncestorCredit | None = None,
) -> list[_J]:
    """``found`` (one run's jobs; the walk is newest run first), each job kept as REJECTED evidence (it still
    defines the shard set, proves nothing) when the run is on an ancestor whose diff to ``sha`` touches what the
    suite covers, or its shard is in ``red``: red on a NEWER run of ``sha`` itself. ``credit`` may lift the diff's
    rejection: when it answers ``""`` for the changed paths, other evidence on ``sha`` covers every one of them.
    Without it (or when it refuses) the rule is unchanged, and its refusal is appended to the rejection."""
    head = found[0].head_sha if found else sha
    if head == sha:
        voided = [job.rejected(f"{job.name} is red on a newer run of {sha}", covered=False)
                  if job.conclusion == "success" and job.name in red else job for job in found]
        red.update(job.name for job in found if job.conclusion in _RED)
        return voided
    note = ancestor_rejection(config, head, sha, cache)
    if note and credit is not None:
        body = compare(config, head, sha, cache)
        refused = capped(body) or credit(head, covered_changes(head, sha, body))
        note = f"{note}; {refused}" if refused else ""
    return [job.rejected(note or f"{job.name} is red on the run of {sha}", covered=bool(note))
            if note or job.name in red else job for job in found]


def proof_floor(found: Sequence[_Job], sha: str, cache: CompareCache) -> datetime | None:
    """The committer date of the ancestor whose run ``found`` was just REJECTED for a covered diff (no credit
    lifted it), else ``None``.

    A run created before that date tested an OLDER head, whose diff to ``sha`` holds every change of this one, so
    its jobs could only be rejected too: the walk skips it (hstack 0.15.88: reading every run of the 192 h window
    ran out the 600 s budget). An exact revert could make such an older diff exempt-only; skipping it then refuses,
    never accepts, so the fence only gets stricter. Read from the compare body :func:`apply` already fetched."""
    head = found[0].head_sha if found else sha
    if head == sha or not found[0].covered_diff or head not in cache:
        return None
    base = cache[head].get("base_commit")
    commit = base.get("commit") if isinstance(base, dict) and base.get("sha") == head else None
    committer = commit.get("committer") if isinstance(commit, dict) else None
    stamp = committer.get("date") if isinstance(committer, dict) else None
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")) if isinstance(stamp, str) else None


def raise_floor(floor: datetime, found: Sequence[_Job], sha: str, cache: CompareCache) -> datetime:
    """``floor`` (the run creation :func:`behind_floor` compares with) raised to :func:`proof_floor` when that is later,
    saying so on stderr."""
    candidate = proof_floor(found, sha, cache)
    if candidate is None or candidate <= floor:
        return floor
    print(f"deploy-evidence: run {found[0].run_id} on ancestor {found[0].head_sha[:12]} is rejected for its diff; "
          f"runs created before {candidate:%Y-%m-%dT%H:%M:%SZ} tested older heads and are skipped once a "
          "complete run is read", file=sys.stderr)
    return candidate


def behind_floor(run: dict[str, object], created: datetime, floor: datetime, sha: str, jobs: Sequence[_Job]) -> bool:
    """Whether the walk skips ``run``, created before ``floor`` (:func:`raise_floor`): never a run on ``sha`` itself,
    since the floor is a committer date, which the committing machine's clock may set later than the push; and none
    until ``jobs`` hold a COMPLETE run, since only that one defines the shard set and a targeted run never does (the
    owed shards would go unnamed). After a re-partition (``other_set``) no older run can define the target's set
    either, so the first whole run on another set ends that search too (hstack#6569: it read the whole 192 h window);
    not while a shard is red on ``sha`` itself, with no newer green of it there, since the refresher then dispatches the OTHER owed shards by name, and
    after a partition that moved and moved back an older run still names them. A skipped run on another head could only
    refuse, never accept."""
    tip = sorted((job for job in jobs if job.head_sha == sha), key=lambda job: job.run_id)
    passed = {job.name: job.run_id for job in tip if job.conclusion == "success"}
    tip_red = any(job.conclusion in _RED and job.run_id > passed.get(job.name, 0) for job in tip)
    return (created < floor and field_text(run, "head_sha", "a producer run") != sha
            and any(job.complete or (job.other_set and not tip_red) for job in jobs))


def rejected_notes(jobs: Sequence[_Job], owed: Collection[str]) -> str:
    """``; <note>`` for the latest run holding rejected evidence of an owed shard: why its green was refused."""
    relevant = [job for job in jobs if job.stale and job.name in owed]
    latest = max((job.run_id for job in relevant), default=0)
    return "".join(f"; {note}" for note in sorted({job.stale for job in relevant if job.run_id == latest}))


def proof_heads(jobs: Sequence[_Job], proven: dict[str, str]) -> str:
    """The head(s) the proving jobs ran on, named in a SATISFIED message."""
    return ", ".join(sorted({job.head_sha for job in jobs if job.head_sha and proven.get(job.name) == job.url})) \
        or "an unrecorded head"


def no_eligible_run(jobs: Sequence[_Job], runs: Collection[int]) -> str:
    """Why none of the COMPLETE runs ``runs`` may define the proof (all rejected for a covered diff), else ``""``."""
    if any(job.complete and job.run_id in runs and not job.covered_diff for job in jobs):
        return ""
    return "no eligible COMPLETE producer run: " + "; ".join(sorted({job.stale for job in jobs if job.covered_diff}))
