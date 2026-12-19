"""Part of ``runner_launchagent``, split out for the size cap (#1489).

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:  # names this part gets at runtime by injection or through _seam()
    from runner_launchagent import RunnerLaunchAgentError

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _out_of_scope_error(
    data: dict[str, object], path: Path, runner_root: Path
) -> RunnerLaunchAgentError | None:
    """The scope verdict: ``None`` when in scope, else out-of-scope or UNKNOWN."""

    needles, incomplete = _seam()._scope_needles(runner_root)
    if _seam()._mentions_a_runner(data, needles):
        return None
    if incomplete:
        # Nothing we know of is mentioned, but a sibling runner root we could
        # not list might be: the scope is unknown, so fail closed (exit 2).
        return _seam().RunnerLaunchAgentError(f"LaunchAgent plist {path}: {incomplete}")
    label = data.get("Label")
    shown = label if isinstance(label, str) else ""
    return _seam().RunnerLaunchAgentOutOfScopeError(
        f"LaunchAgent {shown or '<unusable Label>'} at {path} is OUT OF SCOPE for runner "
        f"root {runner_root}: its Label does not start with {_seam()._RUNNER_LABEL_PREFIX!r} and no "
        f"string in it mentions a runner root or {_seam()._RUNNER_SERVICE_NAME} (not a proof of "
        "foreignness; see hstack#1537)",
        label=shown,
    )


# The set of LaunchAgents on a machine is a property of THAT machine, not of a
# repository, so the declaration lives in a file on the host rather than in
# repo config that every consumer would inherit. The default path names no
# user, project, or host; an absent default file simply declares nothing, which
# is the correct starting policy.
_DEFAULT_SKIP_LIST = "~/.config/runner-maintain/skip-labels"


# launchd prints the running pid of a job at one level of indentation inside
# ``launchctl print``. Anchoring on that indentation keeps a nested block from
# supplying a pid for a job that has none.
_LAUNCHD_PID_LINE = re.compile(r"^\tpid = (\d+)$", re.MULTILINE)


# launchd also prints, at that same indentation, the plist path the loaded job
# was created FROM. That line is what BINDS an observation to the candidate: a
# label is not a unique key, because several plists may declare the same Label
# while only one of them is loaded. Without this binding an unloaded
# runner-owning plist would inherit the observed state of an unrelated loaded
# job that happens to share its Label, be called foreign, and be skipped by the
# ownership scan -- which is precisely the duplicate-service breakage the scan
# exists to prevent (hstack#1542).
_LAUNCHD_PATH_LINE = re.compile(r"^\tpath = (.+)$", re.MULTILINE)


# ``lsof`` is asked for EVERY descriptor of a process, not a chosen few. An
# allowlist of places to look is the same mistake as an allowlist of spellings
# to scan: ``/bin/bash /runner-root/runsvc.sh`` has an outside-root cwd and
# ``/bin/bash`` as its txt image while it is actively running a script inside
# the runner root, so a cwd+txt probe reports the running owner as reaching
# nothing (hstack#1542). The script is visible instead as an open regular file
# and, for a mapped interpreter payload, as a mapped region -- both of which
# only a full descriptor listing reports.
#
# These two remain REQUIRED: a process that reports neither where it is nor
# what it is executing has not been placed at all, and its silence must not be
# read as "reported nothing inside".
_REQUIRED_DESCRIPTORS = ("cwd", "txt")


# A launchd job is not only its reported process. A supervisor may sit outside
# the runner root and wait on a child that runs the runner service INSIDE it,
# so observing the reported pid alone would miss the process that reaches this
# runner. Every descendant is therefore observed under the same ``lsof``
# authority, and a descendant that cannot be observed leaves an inside-root
# path unruled-out, which is UNDETERMINED.
#
# The walk is bounded so a fork-storm cannot make an ownership scan unbounded;
# exceeding the bound is itself UNDETERMINED.
_MAX_OBSERVED_PROCESSES = 256


class _SkipDeclaration(NamedTuple):
    """One operator declaration: a PLIST PATH, its label, and where it was written.

    The path is the identity. ``Label`` is not a key over plists -- several
    plists may declare the same one -- so keying a declaration by label makes
    the operator's statement about ONE file silently cover any file that names
    itself the same way, which is an unobserved assertion about something the
    operator never wrote about (hstack#1542).

    ``label`` is kept as the operator's cross-check on the path, not as a
    lookup key: if the plist at ``path`` no longer carries it, the file has
    been replaced under a standing declaration and that is refused loudly
    rather than honoured.
    """

    path: Path
    label: str
    line: int


class _SkipList(NamedTuple):
    """The plists the operator declared skippable, keyed by canonical path."""

    source: Path
    declarations: dict[Path, _SkipDeclaration]


def _load_declared_plist(plist: Path, skip_list: _SkipList) -> dict[str, object]:
    """``_load_plist``, but an unreadable DECLARED plist says whose declaration it was.

    The load ran before the declaration guard could speak, so a plist that
    passed its existence check and then became malformed produced a bare
    "cannot read" and a generic fail-closed exit: nothing named the skip-list
    source, the line, or the fact that a standing declaration had just been
    WITHHELD. The operator then has no way to know which line to look at, which
    is the whole diagnostic contract for a declared plist (review of
    hstack#1542).

    The verdict is unchanged -- unreadable is still fail-closed, and a
    declaration may only ever speak for a plist whose identity was actually
    checked. Only the message gains the context it always should have had.
    """

    try:
        return _seam()._load_plist(plist, reparse_with_plutil=True)
    except _seam().RunnerLaunchAgentError as exc:
        declaration = skip_list.declarations.get(_seam()._canonical(plist))
        if declaration is None:
            raise
        raise _seam().RunnerLaunchAgentError(
            f"{exc}; {skip_list.source} line {declaration.line} declares this plist "
            f"skippable as {declaration.label!r}, and that declaration is WITHHELD "
            "because the plist could not be examined -- a declaration speaks only "
            "for a file whose identity was actually checked. Repair or remove the "
            "plist, or remove the declaration"
        ) from exc


def _strip_comment(raw: str) -> str:
    """``raw`` without its trailing comment, where a comment marker is DELIMITED.

    One rule for the whole line format: a marker separates fields only where it
    is whitespace-delimited (or begins the line). Splitting on the first ``#``
    anywhere truncated a legal launchd label -- ``label=com.example#worker``
    became ``label=com.example`` -- and the parser then asserted a DIFFERENT
    label than the operator wrote. That is worse than refusing the line: if the
    plist were replaced with one actually labelled ``com.example``, the
    stale-declaration guard would compare the truncated assertion against the
    new label, agree, and let an inconclusive observation skip the replacement
    owner (review of hstack#1542).

    Whole-line only, and now merely a courtesy: a declaration is JSON, and a
    line beginning with a hash is not valid JSON, so a comment could not be
    mistaken for one either way.
    """

    stripped = raw.strip()
    if stripped.startswith("#"):
        return ""
    # Only a WHOLE line is a comment. A trailing comment cannot be supported
    # without making some character special inside the label, and every round
    # of this format that made one found a legal label it then mangled. The
    # cost is stated rather than discovered: put explanatory text on its own
    # line above the declaration.
    return raw.rstrip("\n")


def _declaration_shape(source: Path, number: int, entry: str, why: str) -> RunnerLaunchAgentError:
    """The one refusal, so every rejection shows the same expected shape."""

    return _seam().RunnerLaunchAgentError(
        f"LaunchAgent skip list {source} line {number} reads {entry!r}: {why}. Every "
        "declaration is ONE JSON object naming the plist it spares and the label it "
        "cross-checks, as "
        '{"path": "/absolute/path/to/agent.plist", "label": "com.example.worker"}. '
        "A label alone cannot identify a plist, because several plists may declare "
        "the same one"
    )


def _object_without_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """A JSON object, refusing a repeated key instead of keeping the last one.

    ``json.loads`` resolves ``{"path": "/a", "path": "/b"}`` to ``/b`` silently.
    A declaration is an operator STATEMENT, and a line that states two different
    plists says something the file cannot mean: keeping either one authorises a
    skip the operator did not unambiguously ask for. Two statements about one
    key is an operator error and is reported as one (hstack#1542).
    """

    seen: dict[str, object] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"duplicate key {key!r}")
        seen[key] = value
    return seen


def _declaration_fields(entry: str, source: Path, number: int) -> tuple[str, str]:
    """The declared ``(path, label)``, or a refusal naming what the object got wrong.

    Kept apart from the path policy in ``_parse_declaration`` so that "is this
    a well-formed declaration object?" and "is this a usable plist path?" fail
    with their own diagnosis instead of one mixed message.
    """

    try:
        payload = json.loads(entry, object_pairs_hook=_object_without_duplicate_keys)
    except ValueError as exc:
        raise _declaration_shape(source, number, entry, f"it is not valid JSON ({exc})") from exc
    if not isinstance(payload, dict):
        raise _declaration_shape(
            source, number, entry, f"it is a JSON {type(payload).__name__}, not an object"
        )
    missing = sorted({"path", "label"} - set(payload))
    if missing:
        raise _declaration_shape(source, number, entry, f"it is missing {missing}")
    unknown = sorted(set(payload) - {"path", "label"})
    if unknown:
        # Refused rather than ignored: a typo like "labels" would otherwise
        # leave the cross-check silently unset on a line that looks complete.
        raise _declaration_shape(source, number, entry, f"it has unknown key(s) {unknown}")
    for name in ("path", "label"):
        value = payload[name]
        if not isinstance(value, str) or not value:
            raise _declaration_shape(
                source, number, entry, f"its {name!r} is not a non-empty string"
            )
    return str(payload["path"]), str(payload["label"])


def _parse_declaration(entry: str, source: Path, number: int) -> _SkipDeclaration:
    """One JSON declaration object, or a loud refusal.

    JSON, and not a text line, because the boundary between the two fields
    cannot be inferred from characters that are legal inside BOTH of them.
    Three review rounds each found a legal launchd label that a scan rewrote --
    one holding the marker text, one holding a hash, one with surrounding
    spaces -- and the two position rules that answered them CONTRADICT each
    other: the rightmost delimited marker is required when the PATH contains
    the marker text, and the first is required when the LABEL does. No position
    satisfies both, so the format stopped inferring and started declaring
    (hstack#1542 review rounds 3, 4, 6 and 7).

    Every byte either field may hold is now expressible, escaping is JSON's
    standard and total rule rather than one this file invents, and a malformed
    line is refused with the parser's own diagnosis instead of being silently
    reinterpreted as a different declaration.
    """

    declared_path, declared_label = _declaration_fields(entry, source, number)
    # No metacharacter rejection. ``*``, ``?`` and ``[`` are legal literal bytes
    # in a POSIX filename, so refusing them contradicted the promise above that
    # every byte either field may hold is expressible -- a plist genuinely named
    # ``agent[1].plist`` could not be declared and went on blocking maintenance
    # with no way for the operator to say otherwise. An operator who writes a
    # PATTERN expecting expansion is still refused by name, and at the same
    # moment: ``_assert_declared_plist_exists`` runs on the very next line of
    # the load loop, and a pattern is not the name of any file (hstack#1542
    # review round 15 DESIGN_CONFLICT).
    if not Path(declared_path).is_absolute():
        raise _seam().RunnerLaunchAgentError(
            f"LaunchAgent skip list {source} line {number} declares relative plist "
            f"path {declared_path!r}; which file it names would then depend on the "
            "verifier working directory"
        )
    return _SkipDeclaration(Path(declared_path), declared_label, number)


def _assert_declared_plist_exists(declaration: _SkipDeclaration, source: Path) -> None:
    """A declaration naming a file that is gone is STALE, and says so (exit 5).

    Silently ignoring it would leave the operator believing an agent is still
    declared while the ownership scan has quietly stopped honouring the line.
    """

    try:
        present = declaration.path.exists()
    except OSError as exc:
        # ``Path.exists()`` is not total: an unsearchable parent directory
        # raises PermissionError, and under the shipped 3.9 it is not swallowed
        # the way ``missing_ok`` callers expect. Letting it escape killed
        # ``verify-identity`` with a traceback and exit 1 -- a code the shell
        # reads as "failed to inspect", with no skip-list source, line, plist or
        # cause anywhere in the output. Every failure this module can hit while
        # reading a declaration belongs in its own contract (hstack#1542).
        raise _seam().RunnerLaunchAgentError(
            f"LaunchAgent skip list {source} line {declaration.line} declares plist "
            f"{declaration.path}, which cannot be examined ({exc}); ownership of the "
            "plists this declaration would spare is therefore UNKNOWN"
        ) from exc
    if present:
        return
    raise _seam().RunnerSkipDeclarationConflictError(
        f"LaunchAgent skip list {source} line {declaration.line} declares plist "
        f"{declaration.path}, which does not exist. Declared state: skippable. "
        "Observed state: no such file. A declared path is the LITERAL name of one "
        "file and is never pattern-matched, so a line holding a wildcard lands here "
        "too. The declaration is stale -- remove the line, or point it at the plist "
        "that replaced it",
        label=declaration.label,
    )


def _assert_plist_declared_once(
    earlier: _SkipDeclaration | None, current: _SkipDeclaration, key: Path, source: Path
) -> None:
    """Refuse two declarations about one plist, naming BOTH lines.

    Assignment into the dict would keep the LAST line and validate only its
    label, so an earlier conflicting statement about the same file would never
    be checked against the plist and never surface. Two operator statements
    about one plist is an operator error to report, not something to resolve by
    ordering -- and the two lines need not look alike, because different
    symlink spellings of one path canonicalise to the same file (hstack#1542).
    """

    if earlier is None:
        return
    raise _seam().RunnerLaunchAgentError(
        f"LaunchAgent skip list {source} declares the same plist twice: line "
        f"{earlier.line} names {earlier.path} with label {earlier.label!r} "
        f"and line {current.line} names {current.path} as "
        f"with label {current.label!r}, and both resolve to {key}. Keep one "
        "line; which of the two labels is correct is not something this verifier may "
        "decide for you"
    )


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_DEFAULT_SKIP_LIST', '_LAUNCHD_PATH_LINE', '_LAUNCHD_PID_LINE', '_MAX_OBSERVED_PROCESSES',
    '_REQUIRED_DESCRIPTORS', '_SkipDeclaration', '_SkipList', '_assert_declared_plist_exists',
    '_assert_plist_declared_once', '_declaration_fields', '_declaration_shape', '_load_declared_plist',
    '_object_without_duplicate_keys', '_out_of_scope_error', '_parse_declaration', '_strip_comment',
)
