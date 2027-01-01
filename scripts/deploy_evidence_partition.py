"""Fence reusable shard evidence by the target SHA's exact partition inputs.

Git blob identity permits reuse across unrelated commits, including a reverted
partition change. A producer with different partition inputs cannot define the
target's expected shard set or supply green/red evidence for that set. The
producer workflow is always part of the contract, even if not explicitly listed.

One relaxation, for PROOFS only (``subtractive=True``, hstack#3595): a declared
``subtractive_paths`` input, such as a Mac-only exclusion list, only ever takes
tests OFF the lanes. A head whose copy keeps every line in the target's copy
ran a superset of the target's tests, so its green shards still prove. The red
guard never relaxes: a red fixed by moving its test to Mac-only must read as a
new partition, or that red would block every refresh.

The ASSIGNMENT fence (``partition_fence: assignment``, the default; OPERATOR
RULING 2026-11-09, ported from the reference
consumer): a proof counts when the file→shard assignment, computed by the
verifier's own code over the target tree, is identical to the one its run used.
An option-parsing or wall-check change then voids nothing, and a real
re-partition still voids exactly what moved. A head whose inputs differ from
the target's ONLY in files whose whole effect on a shard job is its assignment
(the suite-shards group's ``assignment_inputs``), beside subtractive ones that
pass the test above, is no longer refused outright: each of its shard jobs
proves only when the digest it RECORDED (the name of its one successful
``assignment sha256:<hex>`` step, read from the jobs listing the verifier
already fetches) equals the digest this checkout's suite-shards code computes
for that job over the target tree (:func:`by_assignment`). A file moved from one
shard to another so voids exactly those two shards. Every uncertainty keeps the
blob fence and is named on stderr: this checkout is not the target or has
tracked changes, the suite-shards code is absent or refuses, a job recorded no
digest. It never counts as a match. ``blob`` is the behaviour before the ruling.
"""

from __future__ import annotations

import base64
import binascii
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, TypeVar

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_api import EvidenceUnavailableError, as_list, as_mapping, field_text, gh_api  # noqa: E402
from deploy_evidence_config import EvidenceConfig  # noqa: E402

Fingerprint = tuple[tuple[str, str], ...]
SCRIPTS = Path(__file__).resolve().parent
#: The name a shard job gives the step that checked its own emission against the plan's digest.
ASSIGNMENT_STEP_PREFIX = "assignment sha256:"
_DIGEST = re.compile(r"[0-9a-f]{64}")
#: The longest one local ``git`` read of the checkout may take; past it the blob fence applies.
GIT_SECONDS = 60


class PartitionInputMissingError(EvidenceUnavailableError):
    """A complete tree proves these inputs are absent or unsupported at this SHA."""


@dataclass(frozen=True)
class TargetAssignment:
    """The target tree's assignment, by this checkout's own suite-shards code."""

    #: ``{shard job name: assignment digest}`` of every declared shard.
    digests: dict[str, str]
    #: The partition inputs whose whole effect on a shard job is its digest.
    covered: frozenset[str]


class _Shard(Protocol):
    name: str
    assignment: str | None
    complete: bool
    other_set: bool


S = TypeVar("S", bound=_Shard)
_TARGETS: dict[str, TargetAssignment | str] = {}
_NAMED: set[str] = set()


class PartitionFence:
    """Compare immutable Git trees, caching each producer head within this scan."""

    def __init__(self, config: EvidenceConfig, target: str, extra_paths: tuple[str, ...] = (), *,
                 subtractive: bool = False) -> None:
        if not config.partition_paths:
            raise EvidenceUnavailableError("deploy_evidence.partition_paths is empty; target coverage is unprovable")
        self.config = config
        # ``extra_paths``: a shard CALLER's own workflow, which decides what it calls (deploy_evidence_shards).
        contract = {f".github/workflows/{config.producer_workflow}", *extra_paths}
        self.paths = tuple(sorted(set(config.partition_paths) | contract))
        self.sha = target
        self.target = read_fingerprint(config, target, self.paths)
        self.cache: dict[str, Fingerprint | None] = {target: self.target}
        self.subtractive = frozenset(config.subtractive_paths) if subtractive else frozenset()
        self.blob_lines: dict[str, frozenset[str]] = {}

    def compatible(self, head: str) -> bool:
        """Only producers with the target's full partition contract are reusable (or its superset: see above)."""
        if head not in self.cache:
            try:
                self.cache[head] = read_fingerprint(self.config, head, self.paths)
            except PartitionInputMissingError:
                # An older complete tree missing a newly-added input is a different partition.
                self.cache[head] = None
        theirs = self.cache[head]
        if theirs is None:
            return False
        return theirs == self.target or self._only_added(dict(set(theirs) - set(self.target)))

    def identical(self, head: str) -> bool:
        """The rule for a run of ``head`` that tested the target itself: every input the same, no superset."""
        return self.compatible(head) and self.cache[head] == self.target

    def assignment_for(self, head: str) -> dict[str, str] | None:
        """The target's digests when ``head`` (read by :meth:`compatible` first) may prove by assignment, else
        ``None``: the blob fence stands (see the module docstring)."""
        theirs = self.cache.get(head)
        if self.config.partition_fence != "assignment" or theirs is None:
            return None
        target = target_assignment(self.sha)
        if isinstance(target, str):
            _name_once(f"deploy-evidence: partition fence: the assignment fence cannot judge {self.sha[:12]} "
                       f"({target}); the blob fence applies, so a run on other partition code proves nothing")
            return None
        rest = {path: blob for path, blob in set(theirs) - set(self.target) if path not in target.covered}
        return target.digests if not rest or self._only_added(rest) else None

    def _only_added(self, differs: dict[str, str]) -> bool:
        """Every input that differs is a subtractive one whose head lines all survive in the target's copy."""
        if not self.subtractive or not differs or not set(differs) <= self.subtractive:
            return False
        mine = dict(self.target)
        return all(self._lines(blob) <= self._lines(mine[path]) for path, blob in differs.items())

    def _lines(self, blob: str) -> frozenset[str]:
        if blob not in self.blob_lines:
            self.blob_lines[blob] = read_blob_lines(self.config, blob)
        return self.blob_lines[blob]


def _name_once(line: str) -> None:
    if line not in _NAMED:
        _NAMED.add(line)
        print(line, file=sys.stderr)


def recorded_assignment(job: dict[str, object]) -> str | None:
    """The digest a shard job recorded: its ONE ``assignment sha256:`` step, well formed and successful."""
    steps = job.get("steps")
    named = [step for step in steps if isinstance(step, dict)
             and str(step.get("name", "")).startswith(ASSIGNMENT_STEP_PREFIX)] if isinstance(steps, list) else []
    if len(named) != 1 or named[0].get("conclusion") != "success":
        return None
    digest = str(named[0]["name"])[len(ASSIGNMENT_STEP_PREFIX):]
    return digest if _DIGEST.fullmatch(digest) else None


def by_assignment(  # noqa: UP047 -- a TypeVar, not PEP 695 syntax, which a pre-3.12 interpreter cannot parse
    jobs: list[S], digests: dict[str, str], lanes: tuple[str, ...], head: str
) -> list[S]:
    """The jobs of a run on other partition code, judged by assignment: a job proves (``counts``) only when it
    recorded the target's digest for its shard, and the run may define the shard set (``complete``) only when its
    shards are exactly the target's declared ones; a whole run on any other set is marked ``other_set``."""
    declared = {name for name in digests if name.startswith(lanes)}
    same_set = {job.name for job in jobs} == declared
    _name_rejected(jobs, digests, head)
    return [replace(job, complete=job.complete and same_set, other_set=job.complete and not same_set,
                    counts=job.assignment is not None and digests.get(job.name) == job.assignment) for job in jobs]


def _name_rejected(jobs: Sequence[_Shard], digests: dict[str, str], head: str) -> None:
    """Name on stderr every job of ``head`` that proves nothing, and why: no digest, or another one than the target's
    (both digests printed, so an operator can tell which shard moved)."""
    unrecorded = sorted(job.name for job in jobs if job.assignment is None)
    if unrecorded:
        _name_once(f"deploy-evidence: partition fence: {len(unrecorded)} shard job(s) of head {head[:12]} recorded "
                   f"no assignment ({', '.join(unrecorded[:3])}); the blob fence applies: they prove nothing")
    for job in sorted(jobs, key=lambda item: item.name):
        if job.assignment is not None and digests.get(job.name) != job.assignment:
            _name_once(f"deploy-evidence: partition fence: {job.name!r} of head {head[:12]} recorded assignment "
                       f"{job.assignment}, the target's is {digests.get(job.name) or 'undeclared'}: it moved, so this "
                       "job proves nothing")


def target_assignment(sha: str, scripts: Path = SCRIPTS) -> TargetAssignment | str:
    """The target tree's assignment, or WHY it cannot be computed here (remembered per SHA)."""
    if sha not in _TARGETS:
        _TARGETS[sha] = checkout_reason(scripts.parent, sha) or _compute(scripts.parent)
    return _TARGETS[sha]


def _compute(root: Path) -> TargetAssignment | str:
    """The target's assignment by the suite-shards group's own code, or the named reason it cannot be computed.

    ANY failure of that optional group's code (absent, refusing with SystemExit, or a defect) is an assignment
    that cannot be computed, which the ruling answers with the blob fence, never a match: the caller names it on
    stderr, so the broad catch hides nothing and can only make a proof count for LESS.
    """
    try:
        import suite_shard_theme_cli as cli  # noqa: PLC0415 -- the optional suite-shards group, beside this file

        return TargetAssignment(cli.assignment_digests(root), frozenset(cli.assignment_inputs()))
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- see the docstring: the fallback is the stricter fence
        return f"the suite-shards assignment cannot be computed: {type(exc).__name__}: {exc}"


def _git(root: Path, *args: str) -> tuple[int, str]:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False,
                              timeout=GIT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:  # no git, or no answer: not proven to be the target
        return 127, str(exc)
    return done.returncode, (done.stdout if done.returncode == 0 else done.stderr).strip()


def checkout_reason(root: Path, sha: str) -> str:
    """Why ``root`` is not exactly ``sha``'s tree, or ``""``: the digests are computed over this checkout."""
    code, head = _git(root, "rev-parse", "HEAD")
    if code != 0:
        return f"`git rev-parse HEAD` in {root} exited {code}: {head!r}"
    if head != sha:
        return f"this checkout ({root}) is at {head[:12]}, not the target"
    code, dirty = _git(root, "status", "--porcelain", "--untracked-files=no")
    if code != 0:
        return f"`git status` in {root} exited {code}: {dirty!r}"
    return f"this checkout ({root}) has tracked changes: {dirty.splitlines()[:3]}" if dirty else ""


def read_blob_lines(config: EvidenceConfig, blob: str) -> frozenset[str]:
    """The non-blank, stripped lines of one Git blob; an unreadable answer raises (never "compatible").

    The decode is STRICT: a lenient one drops invalid characters, so garbled or
    cut-short content would read as FEWER lines, and fewer lines always pass
    the subset test. Only the line breaks GitHub inserts are removed, and the
    decoded length must equal the blob's ``size``.
    """
    endpoint = f"repos/{config.repo}/git/blobs/{blob}"
    answer = as_mapping(gh_api(endpoint, login=config.github_login), endpoint)
    content, size = answer.get("content"), answer.get("size")
    if answer.get("encoding") != "base64" or not isinstance(content, str) or not isinstance(size, int):
        raise EvidenceUnavailableError(f"{endpoint}: blob content is unreadable (encoding {answer.get('encoding')!r})")
    try:
        raw = base64.b64decode("".join(content.split()), validate=True)
        text = raw.decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise EvidenceUnavailableError(f"{endpoint}: blob is not base64 UTF-8 text: {exc}") from exc
    if len(raw) != size:
        raise EvidenceUnavailableError(f"{endpoint}: blob decodes to {len(raw)} bytes, its size is {size}")
    return frozenset(line.strip() for line in text.splitlines() if line.strip())


def read_fingerprint(config: EvidenceConfig, sha: str, paths: tuple[str, ...]) -> tuple[tuple[str, str], ...]:
    """Read regular-file blob identities; missing/truncated/unreadable inputs refuse."""
    endpoint = f"repos/{config.repo}/git/trees/{sha}?recursive=1"
    tree = as_mapping(gh_api(endpoint, login=config.github_login), endpoint)
    if tree.get("truncated") is not False:
        raise EvidenceUnavailableError(
            f"{endpoint}: Git tree completeness is unproven (truncated={tree.get('truncated')!r})")
    wanted = set(paths)
    found: dict[str, str] = {}
    for value in as_list(tree.get("tree"), endpoint):
        row = as_mapping(value, endpoint)
        name = str(field_text(row, "path", endpoint))
        if name not in wanted:
            continue
        if row.get("type") != "blob" or row.get("mode") not in {"100644", "100755"}:
            raise PartitionInputMissingError(f"{endpoint}: partition input {name} is not a regular file")
        blob = str(field_text(row, "sha", endpoint))
        if not blob or name in found:
            raise EvidenceUnavailableError(f"{endpoint}: missing blob identity or duplicate input for {name}")
        found[name] = blob
    missing = sorted(wanted - set(found))
    if missing:
        raise PartitionInputMissingError(f"{endpoint}: partition inputs missing at SHA {sha}: {missing}")
    return tuple(sorted(found.items()))
