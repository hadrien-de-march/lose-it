"""PIN the GitHub ACCOUNT a fleet entry point's ``gh`` calls run under.

Sibling of :mod:`codex_own_pr._gh_cli`, which answers "WHICH gh binary";
this module answers "as WHICH ACCOUNT".

The defect
----------
``~/.config/gh/hosts.yml`` is ONE file shared by every project on a
developer machine, and a fleet host is routinely logged into several
accounts at once (the fleet's own org -> account map,
``scripts/_daemon_gh_user_map.json``, currently names two). Whichever
account is ``active`` in that file is the identity every un-pinned ``gh``
call inherits. Any other project running ``gh auth switch`` / ``gh auth
login`` therefore re-points every un-pinned ``gh`` on the machine, and
calls against a PRIVATE repo the newly-active account cannot see answer::

    GraphQL: Could not resolve to a Repository with the name '<owner>/<repo>'.

That reads as "the repository does not exist" or "my token lost a scope",
so sessions misdiagnose it and long-running automation goes blind.

Switching the account back is NOT the fix: measured 2026-09-12 a switch
held for MINUTES before the peer project flipped it again, and the peer
has an equally legitimate claim on the shared file.

The fix
-------
``gh auth token --user <login>`` returns THAT account's token whichever
account is active, and ``$GH_TOKEN`` outranks ``hosts.yml``. Resolving one
ONCE at entry therefore freezes the identity for the rest of the process
and for every ``gh`` child it spawns, immune to a concurrent switch.

Two rules this module will not bend
-----------------------------------
* It NEVER falls back to the ambient account. An unresolvable identity
  raises :class:`GhAccountPinError` naming the expected account, the
  active one and the remedy — a silent fallback recreates exactly the
  invisible failure being fixed.
* It NEVER overwrites a caller's ``GH_TOKEN``/``GITHUB_TOKEN``. That is
  the documented escape hatch and the shape CI uses.

``GH_CONFIG_DIR`` (the per-daemon isolation of hstack#870) is a STRONGER
pin than this one — a private ``hosts.yml`` no peer can reach — so when it
is set this module stands down rather than second-guessing it. That is an
explicit hand-off to a named mechanism, not a fallback to the shared file.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import NamedTuple

#: Explicit override for the expected account, for trees whose ``origin``
#: remote is not a github.com URL (a synthetic test tree, most of all) or
#: whose owner is not the account login. Deliberately generic: hstack is
#: shared by several consumer repos.
ACCOUNT_ENV_VAR = "HSTACK_GH_ACCOUNT"

#: Environment variables that already carry a deliberate credential.
PRESET_TOKEN_ENV_VARS: tuple[str, ...] = ("GH_TOKEN", "GITHUB_TOKEN")

#: ``gh auth token`` reads a LOCAL credential store, so a healthy call is
#: milliseconds. The only thing that takes longer is a keychain prompt a
#: non-interactive shell can never answer, and that is a wedge, not an answer.
GH_TIMEOUT_SECONDS = 8.0

#: Canonical org -> gh-account map, the same file
#: ``scripts/setup-daemon-gh-config.sh`` keys the per-daemon isolation on.
#: Read from the package's own parent directory so the two mechanisms can
#: never disagree about which account owns an org.
USER_MAP_FILENAME = "_daemon_gh_user_map.json"

_REMOTE_OWNER = re.compile(r"github\.com[:/]+(?P<owner>[^/]+)/")
_ACTIVE_ACCOUNT = re.compile(r"account (?P<login>[A-Za-z0-9][A-Za-z0-9._-]*)")


class GhAccountPinError(RuntimeError):
    """The identity could not be pinned, and the message names WHICH account."""


class _Outcome(NamedTuple):
    """What a probe command DID, keeping the cause of a failure to run.

    ``completed`` is ``None`` exactly when the command never ran, and then
    ``failure`` names why (a missing binary, a timeout). Collapsing those two
    into a bare ``None`` is what made "gh is not installed", "the keychain
    prompted and timed out" and "that account is not logged in" produce the
    same remedy.
    """

    completed: subprocess.CompletedProcess[str] | None
    failure: str


def _run(cmd: list[str], cwd: str | None = None) -> _Outcome:
    env = dict(os.environ)
    env["GH_PROMPT_DISABLED"] = "1"
    env["GH_NO_UPDATE_NOTIFIER"] = "1"
    try:
        completed = subprocess.run(
            cmd,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return _Outcome(None, f"{cmd[0]!r} not found on PATH")
    except subprocess.TimeoutExpired:
        return _Outcome(
            None,
            f"`{' '.join(cmd)}` timed out after {GH_TIMEOUT_SECONDS}s "
            "(a keychain prompt a non-interactive shell cannot answer looks "
            "exactly like this)",
        )
    except OSError as exc:
        return _Outcome(None, f"`{' '.join(cmd)}` could not be run: {exc}")
    return _Outcome(completed, "")


class _OwnerProbe(NamedTuple):
    """The derived owner, or the CAUSE the derivation failed.

    ``cause`` is empty exactly when ``owner`` is set. Collapsing "git is not
    installed", "the probe timed out", "git exited non-zero" and "the remote is
    not a github.com URL" into a bare ``None`` made the refusal assert the last
    of those about all four.
    """

    owner: str | None
    cause: str


def _origin_owner(repo_root: str | None) -> _OwnerProbe:
    """The owner segment of the ``origin`` remote URL, or why there is none."""
    where = repo_root or os.getcwd()
    outcome = _run(["git", "remote", "get-url", "origin"], cwd=repo_root)
    if outcome.completed is None:
        return _OwnerProbe(None, f"{outcome.failure} (probing {where})")
    if outcome.completed.returncode != 0:
        detail = (outcome.completed.stderr or outcome.completed.stdout or "").strip()
        return _OwnerProbe(
            None,
            f"`git -C {where} remote get-url origin` exited "
            f"{outcome.completed.returncode}: {detail or '(no output)'}",
        )
    url = outcome.completed.stdout.strip()
    match = _REMOTE_OWNER.search(url)
    if match is None:
        return _OwnerProbe(
            None,
            f"the `origin` remote of {where} is {url!r}, which is not a "
            "github.com URL",
        )
    return _OwnerProbe(match.group("owner"), "")


def _user_map() -> dict[str, str]:
    """The canonical org -> account map. An unreadable map is a REFUSAL.

    Swallowing a missing, unreadable or malformed map into ``{}`` would send
    every org straight to the unmapped path, so a consumer whose gh LOGIN
    differs from its ORG would silently resolve to its ORG and then be told to
    log in as an account that does not exist. Naming the map and the cause is
    the only diagnosis that leads anywhere.
    """
    path = Path(__file__).resolve().parent.parent / USER_MAP_FILENAME
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GhAccountPinError(
            f"cannot read the canonical org->account map at {path}: "
            f"{type(exc).__name__}: {exc}. Without it an org whose gh login "
            "differs from its owner segment would resolve to the WRONG "
            "account and the remedy would name an account that does not "
            f"exist. Fix the file, or set {ACCOUNT_ENV_VAR}=<login> to bypass "
            "the lookup entirely."
        ) from exc
    if not isinstance(loaded, dict):
        raise GhAccountPinError(
            f"the canonical org->account map at {path} is not a JSON object "
            f"(parsed as {type(loaded).__name__}); it maps an org segment to a "
            "gh account login."
        )
    return {str(k): str(v) for k, v in loaded.items()}


def expected_account(repo_root: str | None = None, owner: str | None = None) -> str | None:
    """The account this repo's ``gh`` calls must authenticate as, or ``None``.

    Resolution order, most explicit first:

    1. ``$HSTACK_GH_ACCOUNT``.
    2. ``owner`` (e.g. parsed from an explicit ``--repo <owner>/<name>``),
       else the ``origin`` remote's owner — mapped through
       ``_daemon_gh_user_map.json``. The map is what makes this correct for
       a consumer whose ORG segment differs from its ACCOUNT login.
    3. That owner unmapped, when the map has no entry for it.
    """
    return _expected_account(repo_root, owner).owner


def _mapped_account(owner: str) -> str:
    """``owner``'s mapped account, else ``owner`` itself. GitHub owner names are case-insensitive, and callers pass
    them in either case (the check-platform board lower-cases its member repos), so the map is read the same way:
    ``datasight-platform`` resolves like ``Datasight-Platform``."""
    by_folded = {org.casefold(): account for org, account in _user_map().items()}
    return by_folded.get(owner.casefold(), owner)


def _expected_account(repo_root: str | None, owner: str | None) -> _OwnerProbe:
    """:func:`expected_account`, keeping the CAUSE when it cannot resolve one."""
    override = os.environ.get(ACCOUNT_ENV_VAR, "").strip()
    if override:
        return _OwnerProbe(override, "")
    if owner:
        return _OwnerProbe(_mapped_account(owner), "")
    probe = _origin_owner(repo_root)
    if probe.owner is None:
        return probe
    return _OwnerProbe(_user_map().get(probe.owner, probe.owner), "")


def active_account() -> str:
    """Whichever account ``gh`` is active as, or ``unknown`` AND why.

    Runs ONLY on the refusal path, where a second failure must not REPLACE the
    first — so this never raises. It must not SWALLOW the second failure
    either: a bare ``unknown`` reads as "gh has no active account", when the
    truth may be that the status probe timed out or was denied, which is a
    different problem with a different fix. The cause rides along in the
    string, so the primary token failure is preserved and the secondary one is
    reported beside it.
    """
    causes: list[str] = []
    for args in (["auth", "status", "--active"], ["auth", "status"]):
        outcome = _run(["gh", *args])
        completed = outcome.completed
        if completed is None:
            causes.append(outcome.failure)
            continue
        match = _ACTIVE_ACCOUNT.search(f"{completed.stdout}\n{completed.stderr}")
        if match:
            return match.group("login")
        detail = (completed.stderr or completed.stdout or "").strip() or "(no output)"
        causes.append(
            f"`gh {' '.join(args)}` exited {completed.returncode} without naming "
            f"an account: {detail}"
        )
    return f"unknown — the status probe itself failed: {'; '.join(causes)}"


def _no_account_error(action: str, cause: str) -> GhAccountPinError:
    return GhAccountPinError(
        f"cannot DERIVE the GitHub account to {action} as — {cause}. "
        f"Fix: set {ACCOUNT_ENV_VAR}=<login> explicitly, or export GH_TOKEN "
        "yourself. Why this refuses: ~/.config/gh/hosts.yml is shared by every "
        "project on this host, so running under whichever account happens to be "
        "active gets an HTTP 404 that looks like a repository you have no "
        "access to."
    )


def _token_failure_cause(expected: str, outcome: _Outcome) -> str:
    """Why ``gh auth token --user <expected>`` produced no token, in words.

    "not logged in", "gh is missing", "the call timed out" and "gh errored"
    each need a DIFFERENT action, so the refusal must not present them all as
    the first one.
    """
    if outcome.failure:
        return outcome.failure
    completed = outcome.completed
    assert completed is not None  # _Outcome: completed is None only on failure
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip() or "(no output)"
        return (
            f"`gh auth token --user {expected}` exited {completed.returncode}: {detail}"
        )
    return f"`gh auth token --user {expected}` succeeded but printed no token"


def _unresolvable_error(action: str, expected: str, cause: str) -> GhAccountPinError:
    return GhAccountPinError(
        f"cannot resolve a gh token for {expected} — refusing to {action} under "
        f"the shared, mutable active account. "
        f"Cause: {cause}. "
        f"Expected account: {expected}. "
        f"Currently ACTIVE gh account: {active_account()}. "
        f"Fix: `gh auth login` as {expected}, or export "
        f"GH_TOKEN=$(gh auth token --user {expected}). Why this refuses: "
        "~/.config/gh/hosts.yml is shared by every project on this host, so an "
        "un-pinned process can be re-pointed mid-run by a peer and gets an HTTP "
        "404 that looks like a repository that does not exist."
    )


def pin_gh_token(
    action: str,
    repo_root: str | None = None,
    owner: str | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    """Freeze ``GH_TOKEN`` in ``env`` (default :data:`os.environ`).

    Returns the login the token belongs to, or ``None`` when the identity was
    already pinned by a stronger mechanism (a caller-supplied token, or the
    per-daemon ``GH_CONFIG_DIR`` isolation) and was therefore left untouched.
    Raises :class:`GhAccountPinError` rather than proceeding under the ambient
    account.
    """
    target = os.environ if env is None else env
    if target.get("GH_CONFIG_DIR", "").strip():
        return None
    for name in PRESET_TOKEN_ENV_VARS:
        if target.get(name, "").strip():
            return None

    probe = _expected_account(repo_root, owner)
    expected = probe.owner
    if not expected:
        raise _no_account_error(action, probe.cause)

    outcome = _run(["gh", "auth", "token", "--user", expected])
    completed = outcome.completed
    token = completed.stdout.strip() if completed is not None and completed.returncode == 0 else ""
    if not token:
        raise _unresolvable_error(action, expected, _token_failure_cause(expected, outcome))

    target["GH_TOKEN"] = token
    return expected
