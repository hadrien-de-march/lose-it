"""Per-file deploy evidence from exact-commit agent-pytest runs (reference port 2026-12, row b8b, part 3).

``bash scripts/gated-pytest.sh --remote <test files>`` runs those files on the EXACT commit through
``agent-pytest.yml`` (``agent_pytest_remote.py``). Before this module the gate counted only full producer runs, so a
release whose diff to the last green full run touched a few files owed a whole new full run (a port of the
reference consumer's generic rule).

THE RULE, every fact read from GitHub for the target SHA ``X`` itself, never from a branch tip:

1. **A run counts only through its sealed artifact.** Its run-name is ``agent-pytest <request> X``, it was
   dispatched on the evidence branch, and ``agent_pytest_github.collect`` accepts its artifact: the artifact names
   ``X`` and matches the seal the trusted recorder job printed. A run on another SHA proves nothing here (but see
   rule 4); one on ``X`` dispatched on another branch is untrusted, NAMED, and counts nothing either way.
1b. **An unreadable run is evidence AGAINST ``X``** (hstack#6306, ``deploy_evidence_agent_lifetime``): a run on
   ``X`` in the window whose sealed result cannot be read may have been red: the gate refuses and names it until a
   complete all-green full run on ``X`` created after its last update; no agent-pytest green clears it.
2. **Green:** pytest's status is 0 and the selection the recorder printed beside the seal is whole test files only
   (no node id, ``-k``, ``-m``, ``--deselect`` or directory; :data:`OUTPUT_ONLY_FLAGS` aside). It proves exactly
   those files on ``X``, and only when the consumer declared ``agent_pytest.whole_file_credit`` (its pytest command
   keeps a whole file's suite selection).
3. **Red** (status 1 failed, 2 interrupted by a collection error, 3 internal error) is evidence AGAINST ``X``,
   whatever it selected: the gate refuses and names the run (:func:`unanswered_reds`). Only ONE newer green run on
   ``X`` with the whole-file credit declaration whose selection holds every test file the red one named (by itself
   or through a node id) answers it (separate greens never combine); a red naming no exact test file never is.
4. **Credit** (:class:`Credit`): a full run on an ANCESTOR whose diff to ``X`` the ancestor rule rejects stands for
   ``X`` when every changed path maps to at least one test module and EVERY module it maps to is green on ``X``
   (rule 2). The map is hstack's ``pytest-targeted`` rule (:func:`targeted_mapper`): the path itself when it is a
   test module, the test modules naming it or a gateway of it, and the declared tree-scan tests. Nothing is
   guessed: an unmapped path, a path only a full run proves (``pyproject.toml``, a ``conftest.py``...), or a map
   that cannot be built (no selector here, a checkout not at ``X``) leaves the ancestor rejected, naming it. A module
   no run on ``X`` proves may be green on a commit whose content is ``X``'s for it (``deploy_evidence_other_runs``).
1c. **Every run on ``X`` counts, in every status; a deleted red still blocks** (``deploy_evidence_agent_journal``).
With no agent-pytest run the verdict is unchanged; ``HSTACK_DEPLOY_EVIDENCE_AGENT_PYTEST=off`` skips this.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy_evidence_agent_journal as journal  # noqa: E402
import deploy_evidence_agent_lifetime as lifetime  # noqa: E402
from deploy_evidence_agent_lifetime import Unreadable  # noqa: E402
from deploy_evidence_api import EvidenceUnavailableError, field_int  # noqa: E402
from deploy_evidence_config import EvidenceConfig  # noqa: E402
from deploy_evidence_gh import gh  # noqa: E402

WORKFLOW = "agent-pytest.yml"
SWITCH_VAR = "HSTACK_DEPLOY_EVIDENCE_AGENT_PYTEST"
TITLE_RE = re.compile(r"agent-pytest (?P<request>\S+) (?P<sha>[0-9a-f]{40})")
#: pytest statuses that say a selected test failed or could not be collected (rule 3).
RED_STATUSES = frozenset({1, 2, 3})
#: Options that change what pytest prints or when it stops, never what it selects.
OUTPUT_ONLY_FLAGS = frozenset({"-q", "-v", "-vv", "-s", "-x", "--exitfirst"})
#: Option pairs that select nothing.
NEUTRAL_PAIRS = frozenset({("-p", "no:cacheprovider")})
#: ``gh run download`` words for an artifact that is gone (retention), which is no result, not an outage.
_GONE = re.compile(r"no valid artifacts|HTTP 404|not found", re.IGNORECASE)

TestsFor = Callable[[str], tuple[frozenset[str], str]]


@dataclass(frozen=True)
class AgentRun:
    """One agent-pytest run on ``X`` whose sealed artifact was read (rule 1)."""

    run_id: int
    rc: int
    #: The whole test files it selected (rule 2), or ``()`` with :attr:`why_not` saying why it proves no file.
    files: tuple[str, ...]
    why_not: str = ""
    #: Every test file its selection names, node ids and options aside: what a red run failed in (rule 3).
    named: tuple[str, ...] = ()
    #: The recorder said the consumer declared ``agent_pytest.whole_file_credit`` (rule 2: only then a green credits).
    credits: bool = False

    @property
    def label(self) -> str:
        return f"agent-pytest run {self.run_id}"


@dataclass(frozen=True)
class AgentEvidence:
    """Every counted run on ``X``, newest first, and every run on ``X`` that counts nothing, named."""

    runs: tuple[AgentRun, ...] = ()
    notes: tuple[str, ...] = ()
    #: False when this source does not exist here (switched off, or no such workflow ever existed).
    read: bool = True
    #: Every run on ``X`` whose result could not be read (rule 1b).
    unreadable: tuple[Unreadable, ...] = ()
    #: Rule 1c: one line per trusted run on ``X`` not completed yet; every trusted run listed, with its last update.
    live: tuple[str, ...] = ()
    listed: tuple[tuple[int, datetime], ...] = ()
    #: The trusted runs on OTHER commits, unread (``deploy_evidence_agent_journal.on_others``).
    others: tuple[dict[str, object], ...] = ()


def enabled(environ: Mapping[str, str] = os.environ) -> bool:
    value = environ.get(SWITCH_VAR, "on")
    if value not in ("on", "off"):
        raise ValueError(f"{SWITCH_VAR}={value!r}: expected 'on' or 'off'")
    return value == "on"


def _test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def whole_files(selection: Sequence[str] | None) -> tuple[tuple[str, ...], str]:
    """Rule 2: ``(the whole test files selected, "")``, or ``((), why the selection proves no whole file)``."""
    if selection is None:
        return (), "its recorder printed no selection"
    tokens: list[str] = []
    for token in selection:
        if tokens and (tokens[-1], token) in NEUTRAL_PAIRS:
            tokens.pop()
            continue
        tokens.append(token)
    extra = [token for token in tokens if token.startswith("-") and token not in OUTPUT_ONLY_FLAGS]
    paths = [token.removeprefix("./") for token in tokens if not token.startswith("-")]
    if extra:
        return (), f"its selection {list(selection)} carries {extra}: only whole test files prove a file"
    if not paths or any("::" in path or not _test_file(path) for path in paths):
        return (), f"its selection {list(selection)} is not whole test files only"
    return tuple(sorted(set(paths))), ""


def named_files(selection: Sequence[str] | None) -> tuple[str, ...]:
    """Every test file ``selection`` names, by itself or through a node id, read with the dispatcher's own parser.

    An option's value (a ``--deselect`` id, a ``-k`` expression) is never a name. A selection that cannot be
    resolved to exact test files (a directory or a non-test path) names nothing, so it never credits a file and a
    later green never clears the red that carried it. A missing parser makes a nonempty selection unreadable: the
    evidence is unavailable (the gate's UNKNOWN), never an empty selection."""
    args = list(selection or ())
    if not args:
        return ()
    argv = _import("agent_pytest_argv")
    if argv is None:
        raise EvidenceUnavailableError(f"cannot resolve the agent-pytest selection {args!r}: agent_pytest_argv.py "
                                       "is not installed here")
    names = {args[index].partition("::")[0].removeprefix("./") for index in argv.positional_indexes(args)}
    if not names or not all(_test_file(name) for name in names):
        return ()
    return tuple(sorted(names))


def _newest_first(evidence: AgentEvidence) -> list[AgentRun]:
    return sorted(evidence.runs, key=lambda run: -run.run_id)


def green_files(evidence: AgentEvidence) -> dict[str, str]:
    """Each test file proven green on ``X`` (rule 2) -> the newest green run that proves it."""
    proven: dict[str, str] = {}
    for run in _newest_first(evidence):
        if run.rc == 0 and run.credits:
            for path in run.files:
                proven.setdefault(path, run.label)
    return proven


def unanswered_runs(evidence: AgentEvidence) -> list[AgentRun]:
    """Rule 3: every red run on ``X`` that no newer green run re-proved, newest first."""
    runs = _newest_first(evidence)
    return [run for position, run in enumerate(runs) if run.rc in RED_STATUSES and not (
        run.named and any(newer.rc == 0 and newer.credits and set(run.named) <= set(newer.files)
                          for newer in runs[:position]))]


def unanswered_reds(evidence: AgentEvidence, sha: str) -> list[str]:
    """Rule 3: one line per red run on ``X`` that no newer green run re-proved, naming the run."""
    reds: list[str] = []
    for run in unanswered_runs(evidence):
        if run.named:
            fix = f"until a newer green run with the whole-file credit covers all of: {', '.join(run.named)}"
            what = ", ".join(run.named)
        else:
            what = "its selection cannot be resolved to exact test files"  # a directory beside a file, -k, -m...
            fix = "and no later green can clear it"
        reds.append(f"{run.label} on {sha[:12]} is red (pytest status {run.rc}; {what}): evidence against this "
                    f"commit {fix}")
    return reds


def judge_credit(changed: Sequence[str], evidence: AgentEvidence, tests_for: TestsFor,
                 elsewhere: Mapping[str, str] | None = None) -> tuple[str, list[str]]:
    """Rule 4, PURE: ``("", one line per credited path)``, or ``(why the credit is refused, [])``."""
    green = {**(elsewhere or {}), **green_files(evidence)}
    refused: list[str] = []
    credited: list[str] = []
    for path in changed:
        tests, why = tests_for(path)
        owed = sorted(tests - green.keys())
        if not tests:
            refused.append(f"{path} has no mapped test ({why})")
        elif owed:
            refused.append(f"{path} maps to {', '.join(owed)}, with no green agent-pytest run on the SHA")
        else:
            runs = sorted({green[test] for test in tests})
            credited.append(f"{path} <- {', '.join(sorted(tests))} ({', '.join(runs)})")
    if refused:
        return "agent-pytest credit refused: " + "; ".join(refused), []
    return "", credited


@dataclass
class Credit:
    """The ancestor rule's agent-pytest credit for ``sha`` (rule 4); records what it granted and refused.

    ``mapper`` builds the file -> tests map once, on the first ancestor that needs it."""

    evidence: AgentEvidence
    mapper: Callable[[], TestsFor]
    granted: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    _tests_for: TestsFor | None = None
    elsewhere: dict[str, str] = field(default_factory=dict)

    def __call__(self, head: str, changed: tuple[str, ...]) -> str:
        """``""`` when ``changed`` (``head..sha``) is covered, else why not."""
        if self._tests_for is None:
            self._tests_for = self.mapper()
        reason, credited = judge_credit(changed, self.evidence, self._tests_for, self.elsewhere)
        if reason:
            self.refused.append(f"ancestor {head}: {reason}")
        else:
            self.granted.extend(f"ancestor {head}: {line}" for line in credited)
        return reason


def _unmapped(why: str) -> TestsFor:
    return lambda _path: (frozenset(), why)


def _git(repo_root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, check=False,
                          timeout=60)
    if proc.returncode != 0:
        raise OSError(f"git {' '.join(args)} in {repo_root} exited {proc.returncode}: {proc.stderr.strip()}")
    return proc.stdout


def _import(name: str) -> ModuleType | None:
    """``name``, or ``None`` when it is not installed here; one that is installed but cannot load is UNKNOWN."""
    try:
        return __import__(name)
    except ModuleNotFoundError as exc:
        if exc.name == name:
            return None
        raise EvidenceUnavailableError(f"{name} is installed but cannot load: {exc}") from exc
    except ImportError as exc:
        raise EvidenceUnavailableError(f"{name} is installed but cannot load: {exc}") from exc


def targeted_mapper(repo_root: Path, sha: str) -> TestsFor:
    """Rule 4's map from hstack's ``pytest-targeted`` selector, built from ``repo_root`` only when it is a clean
    checkout of ``sha``; otherwise every path is unmapped, with the reason."""
    select = _import("pytest_targeted_select")
    if select is None:
        return _unmapped("the pytest-targeted selector (pytest_targeted_select.py) is not installed here")
    try:
        head = _git(repo_root, "rev-parse", "HEAD").strip()
        dirty = _git(repo_root, "status", "--porcelain", "--untracked-files=no").strip()
        if head != sha or dirty:
            return _unmapped(f"the checkout {repo_root} is at {head[:12]}{' with changes' if dirty else ''}, not "
                             f"a clean {sha[:12]}, so its tree cannot map files to tests")
        tracked = select.idx.tracked_files(str(repo_root))
        index = select.idx.build_index(select.load_sources(repo_root, tracked), tracked)
    except (OSError, subprocess.TimeoutExpired, select.SelectionError, select.idx.IndexError_) as exc:
        return _unmapped(f"the test map could not be built ({type(exc).__name__}: {exc})")
    return lambda path: _tests_of(select, index, path)


def _tests_of(select: ModuleType, index: object, path: str) -> tuple[frozenset[str], str]:
    """One path's test modules by the selector's rule, or none and why (a FULL-suite path maps to none)."""
    change = select.ChangedFile(path, "modified")
    try:
        select.check_mapped(path)
    except select.SelectionError as exc:
        return frozenset(), str(exc)
    if reason := select.full_suite_reason([change], 1):
        return frozenset(), f"only a full run proves it: {reason}"
    tests, _gateways = select.affected_by(path, index)
    scans, _report = select.tree_scan_selection([change], getattr(index, "tracked"))
    found = frozenset(tests | scans)
    return found, "" if found else "no test module names it or a code file that names it"


def _runs_on(config: EvidenceConfig, sha: str, now: datetime) -> tuple[list[dict[str, object]],
                                                                       tuple[dict[str, object], ...]] | None:
    """The runs naming ``sha`` in EVERY status (rule 1c), and the others; ``None`` without the workflow."""
    since = now - timedelta(hours=config.proof_ttl_hours)  # the proof window, never the commit date
    window = f"created=>={since - timedelta(days=lifetime.LOOKBACK_DAYS):%Y-%m-%dT%H:%M:%SZ}"
    try:
        listing = journal.with_live(config, WORKFLOW, "event=workflow_dispatch", window)
    except journal.PartialListing as exc:  # journal the runs already collected (#6326 deferral), then UNKNOWN
        collected = journal.on_sha(exc.collected, sha, since, TITLE_RE, unrendered=False)
        seen, stamps = journal.unread_rows(collected, config.branch, f"unread: {exc}")
        raise journal.PartialRead(exc, AgentEvidence(unreadable=tuple(seen), listed=stamps)) from exc
    return None if listing is None else (journal.on_sha(listing, sha, since, TITLE_RE),
                                         journal.on_others(listing, config.branch, sha, since, TITLE_RE))


def _read_run(config: EvidenceConfig, run: dict[str, object], sha: str, client: ModuleType) -> AgentRun:
    """Rule 1 for one run on ``sha``; ``client.RemoteRefusal`` when its result cannot be read."""
    run_id = field_int(run, "id", f"a {WORKFLOW} run")
    match = TITLE_RE.fullmatch(str(run.get("display_title")))
    assert match is not None  # :func:`_runs_on` kept only runs whose run-name matches

    def runner(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
        return gh(argv[1:], login=config.github_login)

    try:
        result = client.collect(runner, Path.cwd(), config.repo, run_id, match["request"], sha)
    except client.CommandFailed as exc:
        if not _GONE.search(str(exc)):
            raise EvidenceUnavailableError(f"agent-pytest run {run_id} on {sha}: {exc}") from exc
        raise client.RemoteRefusal(f"its artifact is gone ({exc})") from exc
    files, why_not = whole_files(result.selection)
    return AgentRun(run_id, int(result.rc), files, why_not, named_files(result.selection),
                    bool(result.whole_file_credit))


def read_evidence(config: EvidenceConfig, sha: str, now: datetime) -> AgentEvidence:
    """Every agent-pytest run on ``sha`` (rules 1, 1b); an unreadable GitHub answer raises (the gate's UNKNOWN)."""
    if not enabled():
        return AgentEvidence(read=False, notes=(f"{SWITCH_VAR}=off: agent-pytest evidence not read",))
    client = _import("agent_pytest_github")
    found = _runs_on(config, sha, now)
    if found is None:
        return AgentEvidence(read=False, notes=(f"{config.repo} has no {WORKFLOW} workflow",))
    runs: list[AgentRun] = []
    unreadable: list[Unreadable] = []
    listing, others = found
    trusted = [run for run in listing if run.get("head_branch") == config.branch]
    notes = [f"agent-pytest run {run.get('id')} on {sha[:12]} counts nothing: it was dispatched on "
             f"{run.get('head_branch')!r}, not {config.branch!r}" for run in listing if run not in trusted]
    listed = tuple((field_int(run, "id", f"a {WORKFLOW} run"), lifetime.last_update(run, f"a {WORKFLOW} run"))
                   for run in trusted)
    for run, stamp in zip(trusted, listed, strict=True):
        try:  # rule 1c: a live run is named in ``live``, never read; a live RETRY's earlier attempts are unreadable
            live = run.get("status") != "completed"
            reasons = lifetime.earlier_attempts(run) if live else _unreadable_why(config, run, sha, client, runs)
        except EvidenceUnavailableError as exc:  # journal what was seen, the failed run included (#6321, #6323)
            unreadable.append(Unreadable(*stamp, f"its result could not be read ({exc})"))
            raise journal.PartialRead(exc, AgentEvidence(tuple(runs), unreadable=tuple(unreadable), listed=listed))
        for why in reasons:
            unreadable.append(Unreadable(*stamp, why))
            notes.append(f"agent-pytest run {run.get('id')} on {sha[:12]} is unreadable: {why}")
    return AgentEvidence(tuple(runs), tuple(notes), unreadable=tuple(unreadable),
                         live=tuple(journal.live_lines(trusted, sha)), listed=listed, others=others)


def _unreadable_why(config: EvidenceConfig, run: dict[str, object], sha: str, client: ModuleType | None,
                    runs: list[AgentRun]) -> list[str]:
    """Rule 1b for one trusted run: why its result (or an earlier attempt's) cannot be read; appends a read run."""
    why = lifetime.earlier_attempts(run)
    if client is None:
        return [*why, "agent_pytest_github.py is not installed here, so its result cannot be read"]
    try:
        runs.append(_read_run(config, run, sha, client))
    except client.RemoteRefusal as exc:
        why.append(str(exc))
    return why


def mapper_for(sha: str) -> TestsFor:
    """:func:`targeted_mapper` on the checkout this group's scripts run from (``scripts/`` sits at its root)."""
    try:
        root = Path(_git(Path(__file__).resolve().parent, "rev-parse", "--show-toplevel").strip())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _unmapped(f"the checkout holding this script could not be found ({exc})")
    return targeted_mapper(root, sha)


def credit_for(evidence: AgentEvidence, sha: str) -> Credit | None:
    """The ancestor credit when some run proves a file green on ``sha``; ``None`` (the rule unchanged) otherwise."""
    return Credit(evidence, lambda: mapper_for(sha)) if green_files(evidence) else None


def record(evidence: AgentEvidence, credit: Credit | None, reds: Sequence[str]) -> dict[str, object]:
    """What the attestation keeps of this source."""
    return {"runs": [{"run": run.label, "rc": run.rc, "files": list(run.files), "why_not": run.why_not,
                      "whole_file_credit": run.credits} for run in evidence.runs],
            "not_counted": list(evidence.notes), "read": evidence.read, "red": list(reds),
            "live": list(evidence.live),
            "unreadable": [{"run": f"agent-pytest run {item.run_id}", "why": item.why} for item in evidence.unreadable],
            "credited": list(credit.granted) if credit else [], "refused": list(credit.refused) if credit else []}
