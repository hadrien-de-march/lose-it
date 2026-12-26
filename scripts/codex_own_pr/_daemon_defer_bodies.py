# Source part of ``_daemon_orchestrate_defer``: tracker labels, the tracking-issue / defer-comment bodies,
# errors, the pickup mutex.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import importlib.util
import subprocess
import sys
from collections.abc import Callable, Sequence
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_labels import _gh_pr_field
    from codex_own_pr._daemon_defer_modes import _ModeSpec
    from codex_own_pr._daemon_defer_review import _run_gh
    from codex_own_pr._daemon_orchestrate_defer import DEFERRED_MEDIUM_LABEL, logger

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


# The label a tracker may carry. The legacy ``codex:fix`` name is accepted for
# the same label-migration window ``_ensure_deferred_medium_label`` exists for
# (hstack#1480): a consumer that has not synced the rename still files under the
# old name, and a tracker this producer cannot see is a tracker it duplicates.
_LEGACY_TRACKER_LABEL = "codex:fix"
_TRACKER_LABELS = (DEFERRED_MEDIUM_LABEL, _LEGACY_TRACKER_LABEL)

# GitHub label names are CASE-INSENSITIVE: a repo cannot hold both ``bug`` and
# ``Bug``, ``--label deferred-medium`` matches a label created as
# ``Deferred-Medium``, and the API echoes back whatever casing the label was
# created with. So every label comparison in this module folds case — an
# exact-casing test rejected a ``Deferred-Medium``-labelled tracker the very
# query that returned it had matched, and filed a duplicate beside it
# (hstack#1566 review HIGH). Folded names are the CANONICAL form used for every
# membership test; the ORIGINAL casing is what gets written back, so a repo's
# own label spelling is never silently renamed.
_TRACKER_LABELS_FOLDED = frozenset(label.casefold() for label in _TRACKER_LABELS)
_LEGACY_TRACKER_LABEL_FOLDED = _LEGACY_TRACKER_LABEL.casefold()


def findings_heading(severity_uc: str) -> str:
    """The findings-section heading, as ONE definition.

    Every producer of the heading calls this, and the matcher that recognises a
    tracking-issue body (``_TRACKING_ISSUE_FINDINGS_HEADING_RE``) is BUILT from
    it over ``_MODE_SPECS``. A matcher restated beside the builder is a matcher
    free to be LOOSER than it, which is precisely how ``^## Source \\S+ findings$``
    came to accept headings no producer ever writes -- and an unrelated
    ``codex:fix`` issue carrying one became adoptable, then body-overwritten
    (hstack#1566 review HIGH). Derivation, not restatement, is what makes that
    class of drift unrepresentable.
    """
    return f"## Source {severity_uc} findings"


def build_tracking_issue_body(
    *,
    spec: _ModeSpec,
    pr_number: int,
    current_head: str,
    owner_slug: str,
    findings_block: str,
    parent_ref: str,
    filer_phrase: str = "Auto-filed by the hstack daemon",
) -> str:
    """Build the ``deferred-medium`` tracking-issue body.

    ONE definition shared by the codex daemon's primary defer path
    (``orchestrate_defer``) and the post-merge MEDIUM-deferral watchdog
    (``medium_defer_watchdog.recover_dropped_defer``). Everything the
    intake (``the deferral flow``) and the merge gate
    (``guarded-gh-pr-merge.sh``) parse is identical across callers — the
    ``Owner: <slug>`` line, the ``**Source SHA:** `<sha>``` stamp, and the
    ``## Source <SEVERITY> findings`` block. Only ``filer_phrase`` varies
    the human provenance sentence (which producer filed it). The default
    reproduces the daemon's historical text byte-for-byte so
    ``orchestrate_defer`` behavior is unchanged.
    """
    # Record the owner as a COURTESY pointer ONLY when it resolves. An empty
    # ``owner_slug`` (ownerless deferral, accepted since the codex-free decouple)
    # must OMIT the ``Owner:`` line entirely — writing ``Owner: `` (empty) would
    # make the watchdog's owner-regex fail to parse it and, on the next sweep,
    # mistake the ownerless tracker for a non-match and file a duplicate
    # (idempotency break). The matcher accepts an ownerless tracker for an
    # ownerless deferral precisely by finding NO ``Owner:`` line.
    owner_line = f"Owner: {owner_slug}\n\n" if owner_slug.strip() else ""
    return (
        f"{filer_phrase} as the tracking issue "
        f"for the {spec.severity_uc} findings deferred from #{pr_number}.\n\n"
        f"{owner_line}"
        f"This OPEN `deferred-medium` issue is the tracking artifact for the "
        f"deferred findings (there is no auto-fixer). Resolve them with a "
        f"normal follow-up PR at your discretion, closing this issue.\n\n"
        f"**Source SHA:** `{current_head}`\n\n"
        f"{findings_heading(spec.severity_uc)}\n\n"
        f"{findings_block}\n\n"
        f"## Source review\n\n"
        f"Parent PR: {parent_ref}. See the parent's latest "
        f"`## Agent Review` comment for full context.\n"
    )


def build_defer_comment_body(
    *,
    spec: _ModeSpec,
    issue_number: int,
    current_head: str,
    findings_block: str,
    deferrer_phrase: str = "Auto-deferred by the hstack daemon.",
) -> str:
    """Build the canonical parent defer comment body.

    ONE definition shared with the watchdog so the recognised first-line
    shape (``MEDIUMs deferred to issue #N``) and the
    ``**Source SHA:** `<sha>``` stamp that ``pr-finish-deferred-merge.sh`` /
    ``guarded-gh-pr-merge.sh`` match on never drift between the two
    producers. Only ``deferrer_phrase`` varies the provenance sentence; the
    default reproduces the daemon's historical text byte-for-byte.
    """
    return (
        f"{spec.defer_first_line_prefix}{issue_number}\n\n"
        f"**Source SHA:** `{current_head}`\n\n"
        f"{deferrer_phrase} The "
        f"`deferred-medium`-labeled tracking issue #{issue_number} captures the "
        f"deferred {spec.severity_uc} findings; they are resolved by a normal "
        f"follow-up PR (no auto-fixer) that closes the issue.\n\n"
        f"{findings_heading(spec.severity_uc)}\n\n"
        f"{findings_block}"
    )


class OrchestrateDeferError(RuntimeError):
    """Raised when the orchestrate function cannot complete a step."""


class _FollowupClaimHeld(RuntimeError):
    """Raised when another live handler owns the parent follow-up claim."""


class _LeaseHandle(Protocol):
    token: str


@lru_cache(maxsize=1)
def _deferral_claim() -> ModuleType:
    """The cross-producer pickup mutex, loaded from beside this package.

    ``deferral_claim`` arbitrates "who is filing the tracker for this
    ``(repo, parent PR, Source SHA)``" on the local host. Until now the daemon
    never touched it: it took the parent PR WRITER LEASE instead, which
    excludes another daemon handler on the same PR but cannot exclude an agent
    session — so the mutual exclusion was VOLUNTARY and bound only the callers
    who ran ``check_deferral_duplicate.py`` themselves.

    Measured consequence, 25 seconds apart: QuantTradingPoule#7073 (this
    daemon, ``2026-08-19T04:07:41Z``) and #7074 (an agent, ``04:08:06Z``) —
    same parent #7072, same Source SHA ``d7f76bd7f9``, same finding, two
    trackers. Exactly the failure ``deferral_claim`` exists to prevent,
    recurring because one of the two producers did not participate.

    Resolved RELATIVE TO THIS FILE, not through ``sys.path``: the daemon is
    sideloaded by path in tests and installed as ``scripts/codex_own_pr/`` in
    consumers, and in BOTH layouts ``deferral_claim.py`` is the sibling of the
    package directory. A name import would depend on a ``sys.path`` this module
    does not control.

    A missing module is a HARD failure, deliberately: proceeding without the
    mutex is what produced #7073/#7074, and a silent fallback would restore
    exactly the voluntary behaviour this change removes. The module ships in
    the same template group as this package, so absence means a broken install.
    """
    path = Path(__file__).resolve().parent.parent / "deferral_claim.py"
    spec = importlib.util.spec_from_file_location("hstack_deferral_claim", path)
    if spec is None or spec.loader is None:
        raise OrchestrateDeferError(
            f"the deferral pickup mutex is not loadable at {path}; refusing to "
            "file a tracking issue outside the critical section agents use"
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    # ``spec_from_file_location`` returns a loader for a path that does not
    # exist, so the check above passes and the FAILURE lands here -- as a raw
    # ``FileNotFoundError``, which ``orchestrate_defer`` does not catch (it
    # catches ``OrchestrateDeferError``). A partially synced consumer therefore
    # terminated this daemon path with a traceback instead of the contextual
    # fail-closed refusal, and the same is true of the sibling this module now
    # loads: ``deferral_claim.py`` imports ``deferral_claim_file.py``, so a
    # consumer that received one file and not the other fails INSIDE the exec
    # (round-4 review of hstack#1693).
    #
    # Caught broadly on purpose. What may go wrong here is "the mutex is not
    # loadable", and the refusal is the same whatever the reason -- a missing
    # sibling, a syntax error from a half-written sync, an unreadable file. The
    # cause is carried in the message rather than distinguished by type, and
    # this stays a HARD failure either way: proceeding without the mutex is
    # what produced #7073/#7074.
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - see the note above
        sys.modules.pop(spec.name, None)
        raise OrchestrateDeferError(
            f"the deferral pickup mutex at {path} could not be loaded "
            f"({type(exc).__name__}: {exc}); refusing to file a tracking issue "
            "outside the critical section agents use. This usually means a "
            "partial sync -- deferral_claim.py and deferral_claim_file.py ship "
            "together and both must be present."
        ) from exc
    return module


# THEME TRACKERS (theme-medium-trackers PR 4; QTP DECIDED #18222 c7273961784 + c7273970531). Under the base
# branch's ``review.medium_trackers.mode: theme`` a MEDIUM deferral appends the parent's SECTION (an issue
# comment) to its theme's open tracker instead of filing ``Deferred MEDIUM findings from #<parent>``. HIGH and
# mixed ultramerge deferrals keep their per-parent tracker, and ``per_parent`` (the default) changes nothing:
# the format, the theme map and the append path are PR 1's ``codex_own_pr/deferral_theme_tracker.py``, loaded
# only once a base branch says ``theme``.

#: A theme section must name an owner; an unresolved one (the per-parent body omits its ``Owner:`` line) says so.
THEME_UNRESOLVED_OWNER = "unresolved"


def _theme_tracker_module() -> ModuleType:
    """``codex_own_pr.deferral_theme_tracker`` (PR 1's append path); a broken install refuses the deferral."""
    scripts_dir = str(Path(__file__).resolve().parent.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        return importlib.import_module("codex_own_pr.deferral_theme_tracker")
    except Exception as exc:  # noqa: BLE001 - any import failure is the same refusal, its cause in the message
        raise OrchestrateDeferError(
            f"review.medium_trackers.mode is theme but codex_own_pr/deferral_theme_tracker.py under {scripts_dir} "
            f"cannot be imported ({type(exc).__name__}: {exc}); re-run hstack sync, the theme files ship together"
        ) from exc


def _theme_gh(dtt: ModuleType) -> Callable[[Sequence[str]], str]:
    """``_run_gh`` for PR 1's append path, failing in ITS error class: ``deferral_tracker_key`` tolerates a
    label that "already exists" only as its own ``OrchestrateDeferError``, which a by-path load of this module
    (tests, ``deferral_restamp``) does not share."""

    def run_gh(args: Sequence[str]) -> str:
        try:
            return _run_gh(list(args))
        except OrchestrateDeferError as exc:
            raise dtt.OrchestrateDeferError(str(exc)) from exc

    return run_gh


def _base_probe(cmd: list[str], *, timeout: int, base_ref: str, repo_root: str) -> subprocess.CompletedProcess[str]:
    """One git probe of the base config; a probe that cannot start or finish is the deferral's refusal, never an
    escaped ``TimeoutExpired`` / ``OSError`` that aborts the daemon (hstack#5481 MEDIUM 4)."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        stderr = exc.stderr if isinstance(exc, subprocess.TimeoutExpired) else None
        raise OrchestrateDeferError(
            f"cannot read origin/{base_ref}:.hstack.yaml in {repo_root} to resolve review.medium_trackers: "
            f"{cmd!r} failed: {type(exc).__name__}: {exc}; stderr={stderr!r}"
        ) from exc


def _base_config_text(repo_root: str, base_ref: str) -> str:
    """``origin/<base>:.hstack.yaml`` in the consumer checkout, fetching the base once when it is not there."""
    show = ["git", "-C", repo_root, "show", f"origin/{base_ref}:.hstack.yaml"]
    first = _base_probe(show, timeout=30, base_ref=base_ref, repo_root=repo_root)
    if first.returncode == 0:
        return first.stdout
    # This worktree's own ref (hstack#5742): the one private-ref fetch command keeps the shared
    # refs/remotes/origin/<base>, which a sibling worktree's fetch races on ("cannot lock ref"), out of it.
    # scripts/ is on sys.path: the only caller, _theme_policy_for_defer, put it there for its sibling too.
    gfl = importlib.import_module("git_fetch_locked")
    private = gfl.private_base_ref(base_ref, "hstack-defer-base")
    fetch = ["git", "-C", repo_root, *gfl.private_base_fetch_args(base_ref, "hstack-defer-base")]
    fetched = _base_probe(fetch, timeout=60, base_ref=base_ref, repo_root=repo_root)
    if fetched.returncode != 0:  # the private ref may still hold an EARLIER fetch's config: never read it stale
        raise OrchestrateDeferError(
            f"cannot fetch origin/{base_ref} into {private} in {repo_root} to resolve review.medium_trackers: "
            f"exit {fetched.returncode}: {fetched.stderr.strip() or '<no stderr>'}"
        )
    reread = ["git", "-C", repo_root, "show", f"{private}:.hstack.yaml"]
    second = _base_probe(reread, timeout=30, base_ref=base_ref, repo_root=repo_root)
    if second.returncode == 0:
        return second.stdout
    raise OrchestrateDeferError(
        f"cannot read origin/{base_ref}:.hstack.yaml in {repo_root} to resolve review.medium_trackers: show "
        f"rc={second.returncode} {second.stderr.strip()!r} after a successful fetch into {private}"
    )


def _theme_policy_for_defer(*, mode: str, pr_number: int, repo: str, repo_root: str) -> object | None:
    """The parent base's tracker policy when it says ``theme`` and this is a MEDIUM deferral, else ``None``."""
    if mode != "medium-only":
        return None
    base = _gh_pr_field(pr_number=pr_number, repo=repo, field="baseRefName")
    if not base:
        raise OrchestrateDeferError(f"PR #{pr_number} in {repo} has no baseRefName; review.medium_trackers unknown")
    scripts_dir = str(Path(__file__).resolve().parent.parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    theme_map = importlib.import_module("_deferral_theme_map")
    try:
        policy = theme_map.read_policy(base, show_base=lambda ref: _base_config_text(repo_root, ref))
    except theme_map.ThemeMapError as exc:
        raise OrchestrateDeferError(f"PR #{pr_number}: {exc}") from exc
    return policy if policy.mode == "theme" else None


def _require_verdict_of_head(verdict: str, *, current_head: str, pr_number: int, repo: str) -> None:
    """Refuse a verdict whose HEADER ``**SHA:**`` line (line 2) is not ``current_head``: the lookup matches the SHA
    anywhere in the body, so an older head's verdict quoting it in a finding must not become this head's section and
    cross-link (#5519). Raised before any tracker or cross-link is written."""
    lines = verdict.splitlines()
    header = lines[1].strip() if len(lines) > 1 else ""
    if header != f"**SHA:** `{current_head}`":
        raise OrchestrateDeferError(
            f"theme tracker for parent #{pr_number} in {repo}: the captured verdict's header SHA line is {header!r}, "
            f"not head {current_head}; refusing to record another head's findings"
        )


def _theme_section_resolver(
    *, policy: object, pr_number: int, repo: str, current_head: str, owner_slug: str, verdict: str,
    run_gh: Callable[[Sequence[str]], str] | None = None,
) -> Callable[[], int]:
    """Under the filing claims: append this parent's section to its theme tracker and return that tracker.

    *verdict* is the ONE verdict read the caller also built the parent's cross-link from: a second read here could
    see a same-head re-review and record other findings than the cross-link (hstack#5481 MEDIUM 2). *run_gh* is the
    ``gh`` runner (default :func:`_theme_gh`); a test passes its in-memory fake."""
    _require_verdict_of_head(verdict, current_head=current_head, pr_number=pr_number, repo=repo)
    dtt = _theme_tracker_module()  # before the runner: a broken install refuses first
    run_gh = run_gh if run_gh is not None else _theme_gh(dtt)

    def resolve() -> int:
        try:
            section = dtt.render_section(
                parent=pr_number, owner=owner_slug.strip() or THEME_UNRESOLVED_OWNER,
                source_sha=current_head.lower(), medium_lines=dtt.checked_lines(run_gh, repo, pr_number, verdict))
            theme = dtt.theme_of(dtt.changed_files(run_gh, repo=repo, parent=pr_number), policy)
            # hstack#6668 (second finding): plan the destination BEFORE the theme lock, as the orchestrator does;
            # under the lock append_section only re-reads the chosen tracker. One permission reader serves both.
            kw = dict(repo=repo, theme=theme, parent=pr_number, source_sha=current_head.lower(), section=section,
                      permission_for=dtt.repo_permission(repo))
            plan = dtt.plan_append(run_gh, **kw)
            with dtt.theme_lock(repo, theme, root=dtt.LOCK_ROOT):
                resolution = dtt.append_section(run_gh, **kw, plan=plan)
                # medium-followups row 2: one open section per parent
                dtt.supersede_after_append(run_gh, **{k: v for k, v in kw.items() if k != "section"},
                                           number=resolution.number, verdict=verdict)
        except (dtt.OrchestrateDeferError, dtt.ThemeSectionError, dtt.ThemeMapError, OSError) as exc:
            raise OrchestrateDeferError(f"theme tracker for parent #{pr_number} in {repo}: {exc}") from exc
        logger.info(
            "orchestrate-defer: PR #%d — section %s on theme %r tracker #%d%s",
            pr_number, "posted" if resolution.posted else "already counted", theme, resolution.number,
            " (filed)" if resolution.created else "",
        )
        return int(resolution.number)

    return resolve


def _theme_tracker_holds_section(
    *, issue_number: int, parent_pr: int, repo: str, title: str, current_head: str
) -> bool:
    """True when ``title`` is a theme tracker's and it COUNTS this parent's section at ``current_head``.

    ``False`` for any other title (the per-parent check decides); a theme tracker without that counted
    section is refused, naming the sections it has, so a parent never merges on another parent's section.
    """
    dtt = _theme_tracker_module()
    if importlib.import_module("_deferral_theme_sections").THEME_TITLE_RE.match(title) is None:
        return False
    run_gh = _theme_gh(dtt)
    try:
        row = dtt._view(run_gh, repo=repo, number=issue_number)
        bodies = dtt._comment_bodies(row, repo=repo, number=issue_number, run_gh=run_gh)
        dtt.parent_section(bodies, parent=parent_pr, source_sha=current_head, tracker=issue_number)
    except (dtt.OrchestrateDeferError, dtt.ThemeSectionError) as exc:
        raise OrchestrateDeferError(
            f"theme tracker #{issue_number} does not hold parent #{parent_pr}'s section — refusing to merge "
            f"parent (fail closed, hstack#1015 (A1b)): {exc}"
        ) from exc
    return True
