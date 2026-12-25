"""A test file proven on ANOTHER commit whose content is the release's for that file (reference port 2026-12, row b21).

``deploy_evidence_agent_pytest`` credits an ancestor's full run when every test module the diff maps to is green on
the release SHA ``X`` itself. This adds a run on another commit. The same blob of the test file alone would say nothing
about the code the test reads (hstack#6236), so the rule asks more.

THE RULE, asked only for a test module ``T`` that no run on ``X`` proves:

1. **Same content.** A trusted agent-pytest run on a commit ``Y`` (dispatched on the evidence branch, live or updated
   inside the proof window) counts for ``T`` only when the diff of the two TREES ``Y`` and ``X`` holds no path that
   maps to ``T`` and no path the map cannot place (a ``conftest.py``, an unnamed file), changelog fragments aside. The
   map is the one rule 4 of ``deploy_evidence_agent_pytest`` uses, built from a clean checkout of ``X``. Which branch
   ``Y`` sits on does not matter then: everything ``T`` is known to read is identical.
2. **The newest such run decides.** Green with the whole-file credit and ``T`` selected whole: ``T`` is proven, and the
   run and its commit are named. Red on ``T``, red naming no exact file, not completed, re-run or unreadable: ``T``
   stays owed, and the run is named. A run that says nothing about ``T`` leaves the next one to decide.
3. **Never skipped in silence.** The walk is newest first and ENDS, naming why, at a commit whose tree cannot be
   compared (gone, or cut by GitHub) and at each bound below: an older green never stands in for a newer run nobody
   read. A read that failed (GitHub's or the local Git store's) is not an answer: it is said on stderr and in the
   evidence record, the shard walk goes on without this source, and a SHA it does not prove otherwise is the gate's
   UNKNOWN, naming the read, never MISSING (:func:`refuse_unread`).

Nothing here runs when ``X`` has a red, unreadable or live run of its own: the gate refuses it anyway. The trees are
compared in the local Git store when it holds ``Y``, else through GitHub's tree listing, which the reads' cache keeps.
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy_evidence_agent_lifetime as lifetime  # noqa: E402
import deploy_evidence_agent_pytest as agent  # noqa: E402
import deploy_evidence_ancestor as ancestor  # noqa: E402
from deploy_evidence_api import (  # noqa: E402
    EvidenceUnavailableError,
    as_list,
    as_mapping,
    field_text,
    gh_api,
)
from deploy_evidence_config import EvidenceConfig  # noqa: E402

#: Bounds of one gate pass: commits compared, trees read from GitHub, artifacts read (two calls each).
MAX_COMMITS = 40
MAX_TREES = 10
MAX_ARTIFACTS = 20

Row = dict[str, object]
Tree = dict[str, tuple[str, str]]


class _Stop(Exception):
    """The walk ends here: what comes next cannot be judged, so nothing older may count."""


def git(*args: str) -> str:
    """Git in the checkout this script runs from; ``OSError`` when it refuses or does not answer."""
    try:
        return agent._git(Path(__file__).resolve().parent, *args)
    except subprocess.TimeoutExpired as exc:
        raise OSError(str(exc)) from exc


@dataclass
class OtherRuns:
    """The agent-pytest runs on other commits than ``sha``, newest first, read only as far as a file needs them."""

    config: EvidenceConfig
    sha: str
    runs: tuple[Row, ...]
    #: Why a file stays owed or the walk ended, for the refusal's message.
    notes: list[str] = field(default_factory=list)
    _changed: dict[str, tuple[str, ...]] = field(default_factory=dict)
    _read: dict[int, agent.AgentRun | str] = field(default_factory=dict)
    _trees: dict[str, Tree] = field(default_factory=dict)

    def green(self, owed: frozenset[str], tests_for: agent.TestsFor) -> dict[str, str]:
        """Each file of ``owed`` the newest run on the same content proves -> that run and its commit."""
        self.notes.clear()
        proven: dict[str, str] = {}
        open_files = set(owed)
        try:
            for row in self.runs:
                if not open_files:
                    break
                commit = _commit(row)
                same = open_files - self._touched(commit, tests_for, open_files)
                if same:
                    settled = self._verdict(row, commit, frozenset(same))
                    proven.update((path, label) for path, label in settled.items() if label)
                    open_files -= settled.keys()
        except _Stop as stop:
            self.notes.append(f"the search ended there: {stop}")
        return proven

    def _touched(self, commit: str, tests_for: agent.TestsFor, wanted: set[str]) -> set[str]:
        """The files of ``wanted`` a run on ``commit`` says nothing about: all of them when the map cannot place one
        changed path."""
        touched: set[str] = set()
        for path in self._diff(commit):
            tests, _why = tests_for(path)
            if not tests:
                return set(wanted)
            touched |= tests
        return touched

    def _diff(self, commit: str) -> tuple[str, ...]:
        """The paths whose content differs between ``commit`` and the target, changelog fragments aside."""
        if commit not in self._changed:
            if len(self._changed) >= MAX_COMMITS:
                raise _Stop(f"{MAX_COMMITS} commits were compared, the bound of one pass")
            paths = self._local_diff(commit)
            names = self._listed_diff(commit) if paths is None else paths
            self._changed[commit] = tuple(sorted(
                name for name in names
                if not name.startswith(ancestor.EXEMPT_PREFIXES) and name not in ancestor.EXEMPT_FILES))
        return self._changed[commit]

    def _local_diff(self, commit: str) -> set[str] | None:
        """The diff by the local Git store, or ``None``, said on stderr, when it lacks one of the two commits (GitHub
        answers then); any other failure of Git raises."""
        pair = (commit, self.sha)
        try:
            store = ("-C", git("rev-parse", "--show-toplevel").strip(), "--no-replace-objects")
            held = git(*store, "rev-list", "--no-walk", "--ignore-missing", *pair).split()
            if lacking := [name for name in pair if name not in held]:
                print(f"deploy-evidence: the local Git store lacks {', '.join(lacking)}; its tree is read from GitHub",
                      file=sys.stderr)
                return None
            found = git(*store, "diff-tree", "-r", "-z", "--name-only", "--no-renames", *pair)
        except OSError as exc:
            raise EvidenceUnavailableError(f"local Git could not compare {commit} with {self.sha}: {exc}") from exc
        return {name for name in found.split("\0") if name}

    def _listed_diff(self, commit: str) -> set[str]:
        theirs, ours = self._tree(commit), self._tree(self.sha)
        return {name for name in theirs.keys() | ours.keys() if theirs.get(name) != ours.get(name)}

    def _tree(self, commit: str) -> Tree:
        """Every entry of ``commit``'s tree but its folders, by GitHub's listing."""
        if commit in self._trees:
            return self._trees[commit]
        if len(self._trees) > MAX_TREES:  # the target's own tree aside
            raise _Stop(f"{MAX_TREES} trees were read from GitHub, the bound of one pass")
        endpoint = f"repos/{self.config.repo}/git/trees/{commit}?recursive=1"
        try:
            body = as_mapping(gh_api(endpoint, login=self.config.github_login), endpoint)
        except EvidenceUnavailableError as exc:
            if "HTTP 404" in str(exc):
                raise _Stop(f"commit {commit[:12]} is gone from GitHub, so its content cannot be compared") from exc
            raise
        if body.get("truncated") is not False:
            raise _Stop(f"GitHub cut the tree of {commit[:12]}, so its content cannot be compared")
        rows = [as_mapping(row, endpoint) for row in as_list(body.get("tree"), endpoint)]
        self._trees[commit] = {str(field_text(row, "path", endpoint)): (str(row.get("mode")), str(row.get("sha")))
                               for row in rows if row.get("type") != "tree"}
        return self._trees[commit]

    def _verdict(self, row: Row, commit: str, same: frozenset[str]) -> dict[str, str]:
        """What this run settles among ``same``: a file -> its label when green, ``""`` when it stays owed."""
        run = self._run(row, commit)
        where = f"agent-pytest run {row.get('id')} on {commit[:12]}, whose content is the same,"
        if isinstance(run, str):
            self.notes.append(f"{where} cannot answer for {', '.join(sorted(same))}: {run}")
            return dict.fromkeys(same, "")
        if run.rc in agent.RED_STATUSES:
            hit = same & set(run.named) if run.named else same
            if hit:
                self.notes.append(f"{where} is red (pytest status {run.rc}) for {', '.join(sorted(hit))}")
            return dict.fromkeys(hit, "")
        if run.rc == 0 and run.credits:
            return dict.fromkeys(same & set(run.files), f"{run.label} on {commit[:12]}, same content")
        return {}

    def _run(self, row: Row, commit: str) -> agent.AgentRun | str:
        """The run's sealed result, or why it has none; an outage raises (the gate's UNKNOWN)."""
        run_id, _stamp = _identity(row)
        if run_id not in self._read:
            if len(self._read) >= MAX_ARTIFACTS:
                raise _Stop(f"{MAX_ARTIFACTS} runs were read, the bound of one pass")
            self._read[run_id] = self._result(row, commit)
        return self._read[run_id]

    def _result(self, row: Row, commit: str) -> agent.AgentRun | str:
        if row.get("status") != "completed":
            return f"it is {row.get('status')}, not completed"
        if hidden := lifetime.earlier_attempts(row):
            return hidden[0]
        client = agent._import("agent_pytest_github")
        if client is None:
            return "agent_pytest_github.py is not installed here"
        try:
            return agent._read_run(self.config, row, commit, client)
        except client.RemoteRefusal as exc:
            return str(exc)


def _identity(row: Row) -> tuple[int, str]:
    run_id = row.get("id")
    if isinstance(run_id, bool) or not isinstance(run_id, int):
        raise EvidenceUnavailableError(f"an agent-pytest run has no integer id: {run_id!r}")
    return run_id, _commit(row)


def _commit(row: Row) -> str:
    match = agent.TITLE_RE.fullmatch(str(row.get("display_title")))
    assert match is not None  # ``deploy_evidence_agent_journal.on_others`` kept only runs whose run-name matches
    return match["sha"]


@dataclass
class WindowCredit(agent.Credit):
    """Rule 4's credit, completed by the runs on other commits for the files no run on the SHA proves."""

    others: OtherRuns | None = None
    unread: str = ""  # the read of another commit's tree or run that failed; nothing more is asked after it

    def __call__(self, head: str, changed: tuple[str, ...]) -> str:
        if self._tests_for is None:
            self._tests_for = cache(self.mapper())  # the same paths come back for every commit compared
        mapped = [self._tests_for(path)[0] for path in changed]
        owed = frozenset().union(*mapped) - agent.green_files(self.evidence).keys()
        self.elsewhere = {}
        # An unmapped path refuses whatever ran elsewhere.
        if self.others is None or self.unread or not owed or not all(mapped):
            return super().__call__(head, changed)
        try:
            self.elsewhere = self.others.green(owed, self._tests_for)
        except EvidenceUnavailableError as exc:
            self.unread = str(exc)
            said = f"ancestor {head}: the runs on other commits than {self.others.sha} could not be read: {exc}"
            self.refused.append(said)
            print(f"deploy-evidence: {said}", file=sys.stderr)
        reason = super().__call__(head, changed)
        return "; ".join([reason, *self.others.notes]) if reason else ""


def refuse_unread(credit: agent.Credit | None, *, proven: bool) -> None:
    """Raise (the gate's UNKNOWN) when a read of another commit's evidence failed and the SHA is not ``proven``."""
    if not proven and isinstance(credit, WindowCredit) and credit.unread:
        raise EvidenceUnavailableError(credit.unread)


def credit_for(config: EvidenceConfig, evidence: agent.AgentEvidence, sha: str) -> agent.Credit | None:
    """The credit for ``sha``; ``None`` (the ancestor rule unchanged) when no run on any commit could grant one."""
    refused = evidence.unreadable or evidence.live or agent.unanswered_runs(evidence)
    if refused or not evidence.others:
        return agent.credit_for(evidence, sha)
    return WindowCredit(evidence, lambda: agent.mapper_for(sha), others=OtherRuns(config, sha, evidence.others))
