"""The ``review.*`` policy knobs of the BASE branch, for ``own_pr_review_state.py``.

``review.medium_blocks_merge``, ``review.fix_mediums_with_high`` and ``review.grades_originals`` as the base
config declares them.

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
:func:`_read_review_medium_blocks_merge` and :func:`_read_review_fix_mediums_with_high`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from gh_bounded_read import READ_FAILURE, bounded_read, read_failure, read_limit_seconds

#: hstack#5742: the fetch-on-miss lands the base in this worktree's OWN ref, refs/worktree/<this tool>/<base>
#: (``git_fetch_locked.private_base_ref``), never the shared ``refs/remotes/origin/<base>`` a sibling
#: worktree's fetch races on (``cannot lock ref``).
_PRIVATE_REF_TOOL = "hstack-review-state"

#: hstack#5809: an explicit checkout to read the base policy from, in place of this module's own.
REPO_DIR_ENV = "HSTACK_OWN_PR_REVIEW_STATE_REPO_DIR"


def git_cwd() -> str:
    """The directory every git call of the classifier runs in: the top of its OWN checkout (hstack#5809).

    Never the caller's working directory: the host janitor runs under launchd with cwd ``/`` (or a
    caller may sit in another repository), and ``origin`` there is not this repository's. The top
    level, not this module's directory, so a path argument such as ``ls-tree -- .hstack.yaml`` names
    the root file. :data:`REPO_DIR_ENV` names another checkout explicitly, resolved to its top level the
    same way (a ``scripts/`` folder of it reads the root ``.hstack.yaml``, hstack#5709); one that is no
    directory, or that no checkout holds, raises naming the variable.
    """
    override = os.environ.get(REPO_DIR_ENV, "")
    if not override:
        return _checkout_root(Path(__file__).resolve().parent)
    if not Path(override).is_dir():  # as given: ``x/missing/..`` is no directory, even if it resolves to one
        raise NotADirectoryError(f"{REPO_DIR_ENV}={override!r} is not a directory; it must name a git checkout")
    named = Path(override).resolve()
    root = _checkout_root(named)
    if not (Path(root) / ".git").exists():
        raise NotADirectoryError(
            f"{REPO_DIR_ENV}={override!r} is inside no git checkout (no .git at or above {named}); "
            "it must name a git checkout or a folder of one"
        )
    return root


def _checkout_root(module_dir: Path) -> str:
    """The nearest directory holding ``.git`` (a clone or a linked worktree) at or above *module_dir*.

    Found on the filesystem, with no git call of its own. *module_dir* itself when there is none: its
    git reads then fail closed, loudly, as a read outside any repository always did.
    """
    for candidate in (module_dir, *module_dir.parents):
        if (candidate / ".git").exists():
            return str(candidate)
    return str(module_dir)


def _read_review_medium_blocks_merge(base_ref: str = "main") -> bool:
    """Read ``review.medium_blocks_merge`` from the BASE branch config
    (``git show origin/<base_ref>:.hstack.yaml``), NOT the PR worktree
    (hstack#1331 review MEDIUM). Reading the worktree would let a PR that flips
    the knob be classified against its own edited value while the base-owned
    merge gate (``guarded-gh-pr-merge.sh``) still enforces the base value —
    routing the daemon toward a deferral the gate would refuse (or vice versa).
    Reading the same base config keeps the classifier and the gate in agreement.
    The base config is parsed with PyYAML — the SAME parser hstack.config
    .load_config and the merge gate (``resolve_medium_blocks_merge``) use on the
    SAME bytes — so the resolution agrees by construction for every YAML shape
    (nested/flow/quoted/anchored/aliased/duplicate keys) instead of a hand-rolled
    lexer chasing PyYAML across an unbounded construct space (hstack#1381);
    missing file / key -> True (strict default), while a PRESENT but non-boolean
    value -> True (conservative: the base-owned gate refuses such a
    value loudly, so the classifier treats the MEDIUM as blocking to agree,
    hstack#1351). When origin/<base> is not present locally, mirror the gate's
    fetch-on-miss (fetch into an explicit tracking ref, then retry) so the two
    read the SAME base and cannot disagree in a shallow/partial clone
    (hstack#1357). A genuinely absent remote base or a base without
    ``.hstack.yaml`` takes the strict True default. Every unreadable/fetch-failed
    state fails closed to True with a loud diagnostic so automation never routes
    a blocking MEDIUM toward merge-now."""

    try:
        config_text = _show_base(base_ref)
        if config_text is None:
            # origin/<base> not present locally (a shallow/partial clone). The gate
            # fetches-on-miss, so a classifier that gave up here would emit
            # medium_only_defer while the gate fetches the same base, reads true, and
            # refuses — the exact disagreement this read exists to prevent
            # (hstack#1357). Fetch into an EXPLICIT ref (a plain fetch in a
            # single-branch clone updates only FETCH_HEAD), this worktree's own
            # (hstack#5742), and retry once from it.
            fetched = _fetch_base(base_ref)
            if isinstance(fetched, bool):
                return fetched
            config_text = _show_base(base_ref, fetched)
            if config_text is None:
                return _unreadable_after_fetch(base_ref, fetched)
    except ReviewKnobError as exc:  # git never answered: a fetch would not say more
        return _fail_closed(base_ref, str(exc))
    return _medium_blocks_from_yaml(base_ref, config_text)


def _fail_closed(base_ref: str, detail: str) -> bool:
    sys.stderr.write(
        "own_pr_review_state: cannot determine review.medium_blocks_merge "
        f"from origin/{base_ref}:.hstack.yaml ({detail}); treating MEDIUM "
        "as blocking to avoid bypassing an opted-in merge gate.\n"
    )
    return True


def _show_base(base_ref: str, ref: str | None = None, *, cwd: str | None = None) -> str | None:
    """``<ref or origin/<base_ref>>:.hstack.yaml`` in *cwd*, by default :func:`git_cwd`; ``None`` when git answers that
    it cannot show it (the ref or the file is not there). A git that never answered, or never started, is no such
    answer: it raises :class:`ReviewKnobError` naming the read failure, so no caller advises a fetch of a base that is
    there."""
    shown, folder = f"{ref or f'origin/{base_ref}'}:.hstack.yaml", git_cwd() if cwd is None else cwd
    try:
        done = bounded_read(["git", "show", shown], cwd=folder)
    except OSError as exc:
        raise ReviewKnobError(f"{READ_FAILURE}: git show {shown} could not start in {folder}: {exc}") from exc
    if (unread := read_failure(done)) is not None:
        raise ReviewKnobError(unread)
    return done.stdout if done.returncode == 0 else None


def _fetch_base(base_ref: str) -> bool | str:
    """Fetch origin's <base> into this worktree's own ref; that ref on success, else the decision.

    ``--refmap=`` keeps git from also moving the shared ``refs/remotes/origin/<base>``, so this fetch
    writes nothing a sibling worktree writes and has no ref-lock race to lose (hstack#5742)."""
    from git_fetch_locked import fetch_private_base  # the one private-ref fetch of every read-only gate

    try:
        return fetch_private_base(git_cwd(), base_ref, _PRIVATE_REF_TOOL, timeout=read_limit_seconds())
    except subprocess.CalledProcessError as exc:
        return _fetch_refused(base_ref, exc)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _fail_closed(base_ref, f"git fetch failed: {exc}")


def _fetch_refused(base_ref: str, exc: subprocess.CalledProcessError) -> bool:
    """A refused fetch: an absent remote base is the strict default, anything else fails closed."""
    try:
        remote_probe = bounded_read(
            ["git", "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{base_ref}"], cwd=git_cwd())
    except OSError as probe_exc:
        return _fail_closed(base_ref, f"fetch failed and remote probe failed: {probe_exc}")
    if remote_probe.returncode == 2:
        return True
    fetch_stderr = (exc.stderr or "").strip() or f"git fetch exited {exc.returncode}"
    probe_stderr = (remote_probe.stderr or "").strip()
    detail = fetch_stderr
    if remote_probe.returncode != 0:
        detail += f"; git ls-remote exited {remote_probe.returncode}: {probe_stderr or 'no stderr'}"
    return _fail_closed(base_ref, detail)


def _unreadable_after_fetch(base_ref: str, ref: str) -> bool:
    """The fetch succeeded and ``git show`` still fails: name the real cause, fail closed."""
    decided = _base_tree_lacks_config(base_ref, ref)
    if decided is not None:
        return decided
    # The tree lists .hstack.yaml but ``_show_base`` could not read the
    # blob. Re-run ``git show`` capturing stderr so the fail-closed names
    # the real cause (partial-clone lazy-fetch/network/auth failure)
    # instead of a generic message (hstack#1381 review MEDIUM).
    return _fail_closed(
        base_ref,
        "base tree contains .hstack.yaml but git show could not read its "
        f"blob (partial-clone lazy fetch or network/auth failure): {_show_base_stderr(ref)}",
    )


def _base_tree_lacks_config(base_ref: str, ref: str) -> bool | None:
    """``True`` when the fetched base tree has no ``.hstack.yaml`` (or is unreadable); ``None`` when it has one."""
    try:
        tree_probe = bounded_read(["git", "ls-tree", "--name-only", ref, "--", ".hstack.yaml"], cwd=git_cwd())
        tree_probe.check_returncode()
    except (subprocess.CalledProcessError, OSError) as exc:
        # ``CalledProcessError.__str__`` reports only the command + rc, so
        # surface the CAPTURED ``git ls-tree`` stderr (a partial-clone,
        # network, or auth cause) instead of a generic message despite
        # ``capture_output=True`` (hstack#1381 review MEDIUM).
        detail = f"fetch succeeded but base tree is unreadable: {exc}"
        tree_stderr = getattr(exc, "stderr", None)
        if tree_stderr:
            detail += f"; git ls-tree stderr: {tree_stderr.strip()}"
        return _fail_closed(base_ref, detail)
    if not tree_probe.stdout.strip():
        return True
    return None


def _show_base_stderr(ref: str) -> str:
    """Why ``git show <fetched base ref>:.hstack.yaml`` fails, for the fail-closed diagnostic.

    This diagnostic retry is best-effort and must never become a new
    failure mode: it runs inside the same fail-closed branch, so a
    timeout/exec failure here has to degrade to the generic message
    rather than escape through ``main`` and crash the classifier
    (hstack#1381 review HIGH).
    """
    try:
        show_probe = bounded_read(["git", "show", f"{ref}:.hstack.yaml"], cwd=git_cwd())
    except OSError as exc:
        return f"diagnostic git show failed: {exc}"
    return (show_probe.stderr or "").strip() or (
        f"git show exited {show_probe.returncode} with no stderr"
    )


def _medium_blocks_from_yaml(base_ref: str, config_text: str) -> bool:
    """``review.medium_blocks_merge`` from the base config bytes, conservative when uncertain."""
    review = _review_mapping(base_ref, config_text)
    if isinstance(review, bool):
        return review
    value = review.get("medium_blocks_merge", True)
    if isinstance(value, bool):
        return value
    # Present but non-boolean (a typo like ``maybe``, or a bare/quoted ``1`` /
    # ``"false"`` that PyYAML resolves to an int/str, not a bool). load_config
    # RAISES here, and the merge gate reports INVALID and refuses; mirror that
    # conservative stance so the classifier steers the own-pr automation toward
    # fixing the MEDIUM in-parent instead of a deferral the gate would reject.
    sys.stderr.write(
        "own_pr_review_state: review.medium_blocks_merge in "
        f"origin/{base_ref}:.hstack.yaml is not a YAML boolean "
        f"({value!r}); treating MEDIUM as blocking to match the merge gate.\n"
    )
    return True


def _review_mapping(base_ref: str, config_text: str) -> dict[object, object] | bool:
    """The ``review`` mapping of the base config, or the fail-closed decision (``True``)."""
    # ``config_text`` is TRUSTED base-branch content (``git show
    # origin/<base>:.hstack.yaml``, NOT the PR worktree), i.e. the SAME bytes
    # hstack.config.load_config reads. Parse it with PyYAML so the classifier
    # resolves review.medium_blocks_merge to EXACTLY what the authoritative loader
    # would for every YAML shape (nested/flow/quoted/anchored/aliased/duplicate
    # keys), agreeing with the merge gate (resolve_medium_blocks_merge, which
    # parses the same bytes the same way) BY CONSTRUCTION rather than a
    # hand-rolled line lexer that kept mis-reading exotic shapes
    # (hstack#1381 review HIGH: nested review, flow-style, quoted keys).
    try:
        import yaml
    except ImportError:
        # PyYAML is a declared hstack dependency, so this only runs on a
        # misconfigured runner whose bare ``python3`` lacks it. The gate keeps a
        # fail-closed lexer for that degraded path; the classifier only routes
        # automation (the gate enforces), and its documented contract is
        # conservative-strict-when-uncertain, so fail closed to True rather than
        # duplicate the lexer or guess.
        return _fail_closed(
            base_ref,
            "PyYAML is unavailable to resolve the base-owned "
            "review.medium_blocks_merge policy the way hstack.config.load_config "
            "does; refusing to guess",
        )
    try:
        data = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        return _fail_closed(base_ref, f"base .hstack.yaml is not parseable YAML: {exc}")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return _fail_closed(
            base_ref, f"base .hstack.yaml top level is {type(data).__name__}, not a mapping"
        )
    review = data.get("review", {})
    if review is None:
        review = {}
    if not isinstance(review, dict):
        return _fail_closed(base_ref, f"review is {type(review).__name__}, not a mapping")
    return review


class ReviewKnobError(ValueError):
    """A base-owned ``review.*`` knob that cannot be read; the CLI exits 2 naming it."""


def _read_review_fix_mediums_with_high(base_ref: str = "main") -> bool:
    """Read ``review.fix_mediums_with_high`` from the BASE branch config (hstack#4295).

    Read from ``git show origin/<base_ref>:.hstack.yaml``, never the PR worktree,
    for the reason :func:`_read_review_medium_blocks_merge` gives: a PR must not
    flip the knob that classifies its own verdict. Missing key -> True (the
    canonical default). Unlike ``medium_blocks_merge`` there is no merge gate to
    agree with, so a PRESENT but non-boolean value, an unparseable base config or
    an unreadable base RAISES :class:`ReviewKnobError` instead of guessing: the
    classifier would otherwise silently route the owner toward a deferral (or
    away from one) on a policy nobody can see.
    """
    return _strict_review_bool(base_ref, "fix_mediums_with_high", True, _show_base)


def read_review_grades_originals(
    base_ref: str = "main", *, show_base: Callable[[str], str | None] | None = None
) -> bool:
    """Read ``review.grades_originals`` from the BASE branch config (hstack#4702, round 8 of #4704).

    The EXPLICIT capability of the repository's reviewer: ``true`` only where
    the rendered Agent Review grades a follow-up's deferred originals (the
    canonical ``agent-review.sh``). The tracker writers record the originals
    manifest only when it is ``true``; it is never inferred from a verdict that
    happens to carry no grades. Missing key -> False (no manifest: the
    follow-up keeps the in-place fix). Strict like
    :func:`_read_review_fix_mediums_with_high`: a non-boolean value or an
    unreadable base raises :class:`ReviewKnobError`.
    """
    return _strict_review_bool(base_ref, "grades_originals", False, show_base or _show_base)


def _strict_review_bool(base_ref: str, key: str, default: bool, show_base: Callable[[str], str | None]) -> bool:
    """``review.<key>`` of the base config; :class:`ReviewKnobError` instead of any guess."""
    try:
        config_text = show_base(base_ref)
    except ReviewKnobError as exc:
        raise ReviewKnobError(
            f"cannot read origin/{base_ref}:.hstack.yaml to resolve review.{key}: {exc}") from exc
    if config_text is None:
        raise ReviewKnobError(
            f"cannot read origin/{base_ref}:.hstack.yaml to resolve review.{key} "
            "(fetch origin first); refusing to guess the base-owned policy"
        )
    value = _fix_policy_review_mapping(base_ref, config_text, key).get(key, default)
    if not isinstance(value, bool):
        raise ReviewKnobError(
            f"review.{key} in origin/{base_ref}:.hstack.yaml must be a YAML boolean "
            f"(true/false); got {type(value).__name__} {value!r}. Omit it to keep the default "
            f"({str(default).lower()})."
        )
    return value


def _fix_policy_review_mapping(base_ref: str, config_text: str, key: str) -> dict[object, object]:
    """The ``review`` mapping of the base config, raising :class:`ReviewKnobError` on any other shape."""
    import yaml

    where = f"origin/{base_ref}:.hstack.yaml"
    try:
        data = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise ReviewKnobError(
            f"{where} is not parseable YAML ({exc}); cannot resolve review.{key}"
        ) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ReviewKnobError(f"{where} top level is {type(data).__name__}, not a mapping")
    review = data.get("review", {})
    if review is None:
        return {}
    if not isinstance(review, dict):
        raise ReviewKnobError(f"review in {where} is {type(review).__name__}, not a mapping")
    return review
