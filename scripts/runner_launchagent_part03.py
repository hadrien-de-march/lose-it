"""Part of ``runner_launchagent``, split out for the size cap (#1489).

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:  # names this part gets at runtime by injection or through _seam()
    from runner_launchagent_part02 import _SkipDeclaration, _SkipList

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _load_skip_list(requested: Path | None) -> _SkipList:
    """Read the operator-declared skip list, or return an empty one.

    A skip list passed explicitly MUST exist -- a typo in the path would
    otherwise silently disable every declaration in it. The default path is
    allowed to be absent, because declaring nothing is the default policy.
    """

    source = Path(os.path.expanduser(str(requested if requested is not None else _seam()._DEFAULT_SKIP_LIST)))
    try:
        text = source.read_text(encoding="utf-8")
    except FileNotFoundError:
        if requested is not None:
            raise _seam().RunnerLaunchAgentError(
                f"requested LaunchAgent skip list {source} does not exist; point "
                "--skip-list at an existing file, or omit it to declare no "
                f"skippable agents (the optional default is {_seam()._DEFAULT_SKIP_LIST})"
            ) from None
        return _seam()._SkipList(source, {})
    except (OSError, UnicodeDecodeError) as exc:
        raise _seam().RunnerLaunchAgentError(f"cannot read LaunchAgent skip list {source}: {exc}") from exc
    declarations: dict[Path, _seam()._SkipDeclaration] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        entry = _seam()._strip_comment(raw)
        if not entry:
            continue
        declaration = _seam()._parse_declaration(entry, source, number)
        _seam()._assert_declared_plist_exists(declaration, source)
        key = _seam()._canonical(declaration.path)
        _seam()._assert_plist_declared_once(declarations.get(key), declaration, key, source)
        declarations[key] = declaration
    return _seam()._SkipList(source, declarations)


def _declaration_for(path: Path, skip_list: _SkipList) -> _SkipDeclaration | None:
    """The declaration written about THIS plist, matched by canonical path only.

    There is deliberately no fallback to a label match. A candidate the
    operator did not write a line about simply has no declaration, whatever it
    calls itself.
    """

    return skip_list.declarations.get(_seam()._canonical(path))


class _LaunchdJob(NamedTuple):
    """A running launchd job PROVEN to originate from the candidate plist."""

    pid: int


def _launchd_report(label: str) -> tuple[str, str]:
    """What ``launchctl print`` says about ``label``, or why it says nothing."""

    domain = f"gui/{os.getuid()}/{label}"
    try:
        result = subprocess.run(
            [_seam()._LAUNCHCTL_BIN, "print", domain],
            check=False,
            capture_output=True,
            text=True,
        )
    except (OSError, ValueError) as exc:
        # ValueError as well as OSError: a plist may carry a Label holding a NUL
        # byte, which passes the non-empty check and is then refused by
        # subprocess itself ("embedded null byte") before any process starts.
        # Uncaught, that ended the whole ownership scan in a traceback on ONE
        # unreadable plist, which is the maintenance-blocking failure this
        # module exists to avoid; it is an unusable probe like any other.
        return "", f"{_seam()._LAUNCHCTL_BIN} print {domain} could not run: {exc}"
    if result.returncode != 0:
        detail = " ".join((result.stderr or result.stdout).split()) or "no stdout or stderr"
        # Whatever launchctl managed to print is returned WITH the reason. A
        # command that fails part-way still emitted what it emitted, and the
        # ``path =`` line among it is a fact about which plist launchd loaded
        # (hstack#1542).
        return result.stdout, (
            f"launchd reports no inspectable job for {domain} "
            f"({_seam()._LAUNCHCTL_BIN} print rc={result.returncode}: {detail})"
        )
    if not result.stdout.strip():
        # rc=0 AND nothing printed. Returning an empty reason here made the
        # caller build a diagnostic ending in a bare "because", so the operator
        # was told the probe failed without being told which probe or how
        # (hstack#1542 review). A success that produced no output is itself the
        # observation worth naming.
        # ``result.stdout`` and not a literal "": whatever was captured is
        # returned beside the reason, which is this module's gather-and-report
        # contract and is pinned by a structural test.
        return result.stdout, (
            f"{_seam()._LAUNCHCTL_BIN} print {domain} exited 0 but printed nothing, so "
            "launchd returned no job description to inspect"
        )
    return result.stdout, ""


def _bind_report_to_candidate(report: str, domain: str, path: Path) -> str:
    """Empty when launchd says this job came from ``path``; else why it did not.

    A Label is not a unique key over plists, so an observation is usable only
    once launchd itself names the plist the loaded job was created from and
    that plist IS the candidate. Anything short of that -- no reported origin,
    several reported origins, or a different origin -- leaves the observation
    unbound and is refused by name rather than assumed to be the same job.
    """

    origins = _seam()._LAUNCHD_PATH_LINE.findall(report)
    if len(origins) != 1:
        return (
            f"launchd reports {len(origins)} originating plist paths for {domain}, so no "
            f"observed process can be bound to candidate plist {path}; a Label alone does "
            "not identify a plist because several plists may declare the same Label"
        )
    # Taken verbatim: the capture is already bounded to one line, and on POSIX
    # every byte but NUL and ``/`` is legal in a filename -- a leading or
    # trailing space belongs to the path launchd reported. Trimming it made a
    # candidate such as ``/tmp/agent.plist `` unable to bind to its own report,
    # so the observation was withheld and maintenance stayed blocked forever.
    origin = _seam()._canonical(origins[0])
    if origin != _seam()._canonical(path):
        return (
            f"launchd reports that the job loaded in {domain} was created from {origin}, "
            f"not from candidate plist {path}; the two share a Label, so the running "
            "process observed there says nothing about this plist"
        )
    return ""


class _LaunchdBinding(NamedTuple):
    """Whether launchd names THIS plist as a loaded job's origin, and its pid.

    ``reason`` is populated whenever the launchd probe reported a problem, even
    when a job WAS found -- a non-zero ``launchctl print`` that still printed a
    parseable origin and pid gives both a positive and a failure, and dropping
    the failure hid the return code and stderr from every later diagnostic
    (hstack#1542).

    ``bound`` is reported separately from ``job`` because the two answer
    different questions. ``job`` is "there is a process to observe"; ``bound``
    is "launchd itself confirmed the loaded job was created from this exact
    file". A declaration may only be applied to a candidate launchd bound,
    which is why a job that is bound but not currently running (``job`` None,
    ``bound`` True) is a different state from one launchd never heard of.
    """

    job: _LaunchdJob | None
    bound: bool
    reason: str


def _launchd_reported_job(label: str, path: Path) -> _LaunchdBinding:
    """The job launchd runs FOR ``path``, or why there is none."""

    domain = f"gui/{os.getuid()}/{label}"
    report, report_reason = _launchd_report(label)
    if not report:
        return _LaunchdBinding(None, False, report_reason)
    # A report may arrive WITH a reason when launchctl failed part-way. What it
    # printed is still parsed -- an origin line is a fact whether or not the
    # command finished -- and the reason is carried alongside every outcome
    # that does not produce a job (hstack#1542).
    unbound = _bind_report_to_candidate(report, domain, path)
    if unbound:
        return _LaunchdBinding(None, False, _also(report_reason, unbound))
    pids = _seam()._LAUNCHD_PID_LINE.findall(report)
    if len(pids) != 1:
        return _LaunchdBinding(None, True, _also(report_reason, (
            f"launchd reports {len(pids)} running pids for {domain}, so the job has no "
            "single process whose identity could be observed"
        )))
    return _LaunchdBinding(_LaunchdJob(int(pids[0])), True, report_reason)


def _also(first: str, second: str) -> str:
    """Join two reasons, keeping both. Neither is dropped for being second.

    An EMPTY side contributes nothing rather than a dangling separator, so a
    caller may pass a reason that is sometimes absent without having to test it
    first -- and, more to the point, without being tempted to drop the present
    one instead.
    """

    return "; ".join(reason for reason in (first, second) if reason)


def _and_the_recheck(uncertain: list[str], identity_changed: str) -> list[str]:
    """The gathering uncertainties, plus the identity recheck if it spoke.

    A LIST, because that is what the observation builders count and summarize.
    Handing them a joined string made each CHARACTER a source: the count was the
    length of the sentence and the summary was its letters (review round 2 of
    hstack#1542, which strict mypy also rejects).
    """

    return [*uncertain, identity_changed] if identity_changed else list(uncertain)


def _unread_sources_note(evidence: _Evidence) -> str:
    """The unreadable sources as a clause that stands BESIDE another fact.

    Distinct from ``_sources_unread``, which speaks for an observation that
    found nothing: that wording ("the absence of a finding says nothing") is
    false next to a positive tree change, which is a finding.
    """

    if not evidence.uncertain:
        return ""
    return (
        f"{len(evidence.uncertain)} source(s) were also unreadable while gathering, so "
        f"what they would have shown is unknown "
        f"({_summarize(evidence.uncertain, len(evidence.uncertain))})"
    )


def _child_pids(pid: int) -> tuple[list[int], str]:
    """The direct children of ``pid``, or why they could not be listed."""

    try:
        result = subprocess.run(
            [_seam()._PGREP_BIN, "-P", str(pid)],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        return [], f"{_seam()._PGREP_BIN} could not list the children of pid {pid}: {exc}"
    # pgrep exits 1 with empty output for a process that simply has no children.
    listed = [int(token) for token in result.stdout.split() if token.isdigit()]
    if result.returncode not in (0, 1):
        detail = " ".join(result.stderr.split()) or "no stderr"
        return listed, (
            f"{_seam()._PGREP_BIN} could not list the children of pid {pid} "
            f"(rc={result.returncode}: {detail})"
        )
    return listed, ""


def _job_process_tree(pid: int) -> tuple[list[int], str]:
    """The processes the job owns, and why the walk may not have found them all.

    Discovery is PARTIAL-SAFE: the pids already found are always returned, even
    when expanding one of them fails. It never answers with an empty list and a
    reason, because that shape says "nothing found" when the truth is "some
    found, more unknown" -- the exact conflation ``_Evidence`` exists to
    prevent, one level upstream of it (hstack#1542).

    The cost of getting this wrong is concrete: a reported parent outside the
    root, a discovered child INSIDE it, and a failure listing that child's own
    children. Discarding the walk leaves only the parent to observe, the
    observation comes back inconclusive, and a bound declaration turns that
    into a skip of a real owner.
    """

    tree = [pid]
    frontier = [pid]
    while frontier:
        children, reason = _child_pids(frontier.pop())
        if reason:
            # The children it DID list are added before giving up, for the same
            # reason the walk keeps what it already found.
            for child in children:
                if child not in tree and len(tree) < _seam()._MAX_OBSERVED_PROCESSES:
                    tree.append(child)
            return tree, reason
        for child in children:
            if child in tree:
                continue
            if len(tree) >= _seam()._MAX_OBSERVED_PROCESSES:
                return tree, (
                    f"the job rooted at pid {pid} owns more than {_seam()._MAX_OBSERVED_PROCESSES} "
                    "processes, so its descendants could not all be observed and an "
                    "inside-root process among them could not be ruled out"
                )
            tree.append(child)
            frontier.append(child)
    return tree, ""


# A running process maps dozens of libraries and resource files, so quoting all
# of them makes a refusal unreadable. Quote the leading entries -- lsof reports
# the working directory and the process's own executable image first, which is
# what an operator checks -- and COUNT the remainder, so the message never
# implies fewer paths were compared than were.
_QUOTED_OBSERVED_PATHS = 3


def _summarize(selected: list[str], total: int) -> str:
    """Quote the leading observed paths and count the rest."""

    quoted = ", ".join(selected[:_QUOTED_OBSERVED_PATHS])
    hidden = len(selected) - _QUOTED_OBSERVED_PATHS
    if hidden > 0:
        quoted += f", and {hidden} further of the {total} paths reported"
    return quoted


class _Evidence(NamedTuple):
    """What every probe of a job's processes produced, accumulated MONOTONELY.

    The three fields are gathered, never traded against each other
    (hstack#1542):

    * ``inside`` -- POSITIVE findings: a path that really did lie inside the
      runner root. Once a finding is in here it cannot be removed. A later
      probe failing says nothing about a process that was already observed
      reaching this runner.
    * ``uncertain`` -- sources that could NOT be read. A probe failure may only
      ever ADD to this. It never subtracts from ``inside`` and never converts a
      positive back into an unknown.
    * ``placed`` -- every concrete path that WAS successfully compared, so a
      refusal can quote what was actually looked at rather than implying more.

    Earlier rounds returned from inside the gathering loops, so an ``lsof``
    failure on the third process discarded an inside-root path found on the
    first -- turning proof this verifier already held into "inconclusive",
    which a declaration could then convert into a skip of a real owner. Gather
    everything, then decide.
    """

    inside: list[str]
    uncertain: list[str]
    placed: list[str]


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_Evidence', '_LaunchdBinding', '_LaunchdJob', '_QUOTED_OBSERVED_PATHS', '_also', '_and_the_recheck',
    '_bind_report_to_candidate', '_child_pids', '_declaration_for', '_job_process_tree', '_launchd_report',
    '_launchd_reported_job', '_load_skip_list', '_summarize', '_unread_sources_note',
)
