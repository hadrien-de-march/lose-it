"""gh identity pinning and the one gh runner for ``hstack-sync-review-feedback.py``.

Split out of that script (a hyphenated entry point, so it loads this module from
beside itself). The script re-exports every name here and keeps ``run_gh`` /
``run_gh_json`` as its own module-level functions, so a caller that patches
those on the script still intercepts every gh call.

A cross-org consumer's account usually cannot see the private hstack repo, and
the hstack account cannot see the consumer (hstack#1977): each repo's calls run
under the account mapped to its OWNER, pinned once before any call.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

try:
    from codex_own_pr._gh_account import (  # noqa: E402
        GhAccountPinError,
        expected_account,
        pin_gh_token,
    )
except ModuleNotFoundError as _exc:  # noqa: E402
    if _exc.name not in ("codex_own_pr", "codex_own_pr._gh_account"):
        raise
    raise SystemExit(
        "hstack-sync-review-feedback: cannot import codex_own_pr._gh_account, the "
        "module that resolves which gh ACCOUNT each repo's calls run as "
        "(hstack#1977). Refusing rather than running every call under one ambient "
        "token, which 404s on whichever repo that account cannot see.\n"
        f"  missing module: {_exc.name}\n"
        f"  expected at:    {Path(__file__).resolve().parent / 'codex_own_pr' / '_gh_account.py'}\n"
        "  fix: enable the scripts template group (it ships codex_own_pr/ beside "
        "this file), then re-run: hstack sync"
    ) from _exc


# The hstack repo upstream findings are filed on and the merge gate verifies them
# in (guarded-gh-pr-merge.sh's HSTACK_REPO names the same repo).
DEFAULT_HSTACK_REPO = "hadrien-de-march/hstack"


class GhIdentity(NamedTuple):
    """The environment one repo's ``gh`` calls run under, and whom it names."""

    account: str
    env: dict[str, str]


# Owner segment -> identity, filled by ``pin_repo_identities`` before any gh
# call. Keyed by OWNER because ``_daemon_gh_user_map.json`` is keyed by owner.
_IDENTITIES: dict[str, GhIdentity] = {}

# What a caller exports to pin ONE identity for the whole process. It names the
# CONSUMER's account, so a foreign org whose mapped account differs sets it aside.
_PROCESS_WIDE_PINS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR")


def _pinned_identity(action: str, owner: str, foreign: bool) -> GhIdentity:
    """Pin ``owner``'s mapped account into a copy of the environment.

    ``foreign`` means "an org whose account differs from the consumer's": the
    caller's process-wide pin is set aside so ``pin_gh_token`` resolves the
    owner's own account with ``gh auth token --user``. ``GH_CONFIG_DIR`` is put
    back afterwards: it still selects the config dir, and the pinned
    ``GH_TOKEN`` outranks its active account.
    """
    env = dict(os.environ)
    if foreign:
        for name in _PROCESS_WIDE_PINS:
            env.pop(name, None)
    login = pin_gh_token(action, owner=owner, env=env)
    if foreign and os.environ.get("GH_CONFIG_DIR"):
        env["GH_CONFIG_DIR"] = os.environ["GH_CONFIG_DIR"]
    return GhIdentity(login or "the caller-pinned identity (GH_TOKEN/GITHUB_TOKEN/GH_CONFIG_DIR)", env)


def pin_repo_identities(consumer_repo: str, hstack_repo: str) -> None:
    """Resolve, BEFORE any gh call, the account each of the two repos needs.

    A cross-org consumer's account usually cannot see the private hstack repo,
    and the hstack account cannot see the consumer (hstack#1977), so one
    ambient token cannot serve both. Accounts come from the fleet org ->
    account map through ``pin_gh_token``, the resolution every other fleet
    entry point uses. The consumer keeps the caller's own pin untouched; only
    an hstack owner mapped to a DIFFERENT account gets its own token.
    """
    consumer_owner = consumer_repo.split("/", 1)[0]
    hstack_owner = hstack_repo.split("/", 1)[0]
    _IDENTITIES.clear()
    consumer = _pinned_identity(f"read and comment on {consumer_repo}", consumer_owner, foreign=False)
    _IDENTITIES[consumer_owner] = consumer
    consumer_account = expected_account(owner=consumer_owner)
    hstack_account = expected_account(owner=hstack_owner)
    if hstack_account == consumer_account:
        _IDENTITIES[hstack_owner] = consumer
        return
    try:
        _IDENTITIES[hstack_owner] = _pinned_identity(
            f"file upstream issues on {hstack_repo}", hstack_owner, foreign=True
        )
    except GhAccountPinError as exc:
        raise RuntimeError(
            f"{hstack_repo} (owner {hstack_owner} -> account {hstack_account}) needs a "
            f"different gh account from the consumer {consumer_repo} (account "
            f"{consumer_account}), and it could not be resolved, so no gh call ran. {exc}"
        ) from exc


def argv_repo(args: list[str]) -> str:
    """The ``owner/name`` a gh argv targets: ``--repo`` or a ``repos/...`` API path."""
    if "--repo" in args:
        return args[args.index("--repo") + 1]
    for arg in args:
        match = re.match(r"^repos/([^/]+/[^/]+)/", arg)
        if match:
            return match.group(1)
    raise RuntimeError(
        f"gh {' '.join(args)} names no --repo and no repos/<owner>/<name> path, so "
        "the account to run it as cannot be chosen"
    )


def _run_gh_text(args: list[str]) -> str:
    repo = argv_repo(args)
    identity = _IDENTITIES.get(repo.split("/", 1)[0])
    if identity is None:
        raise RuntimeError(
            f"gh {' '.join(args)} targets {repo}, but no gh identity was pinned for its "
            f"owner (pinned: {sorted(_IDENTITIES)}); pin_repo_identities must run first"
        )
    result = subprocess.run(
        ["gh", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        env=identity.env,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args)} failed with rc={result.returncode} "
            f"(running as {identity.account} for {repo}): "
            f"{(result.stderr or '').strip() or 'no stderr'}"
        )
    return result.stdout


def hstack_verify_token(consumer_repo: str, hstack_repo: str = DEFAULT_HSTACK_REPO) -> str:
    """The token ``guarded-gh-pr-merge.sh`` needs to READ hstack issues for this consumer, or "" when none is needed.

    The gate reads the cited upstream issues with ``HSTACK_REVIEW_VERIFY_TOKEN`` when set, else with the ambient
    token, which a cross-org consumer's account cannot use on the private hstack repo (hstack#4175). This is the
    same fleet-map resolution ``pin_repo_identities`` gives the filing step, so the two steps of
    ``pr-finish-sync-redirect-merge.sh`` cannot disagree about who reads hstack. "" means the consumer's own
    identity already serves hstack. Raises RuntimeError when the hstack account cannot be resolved.
    """
    pin_repo_identities(consumer_repo, hstack_repo)
    consumer = _IDENTITIES[consumer_repo.split("/", 1)[0]]
    hstack = _IDENTITIES[hstack_repo.split("/", 1)[0]]
    if hstack is consumer:
        return ""
    token = hstack.env.get("GH_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            f"{hstack_repo} needs the gh account {hstack.account}, but resolving it left no GH_TOKEN; "
            "set HSTACK_REVIEW_VERIFY_TOKEN to a token that can read its issues"
        )
    return token


def main(argv: list[str]) -> int:
    """``sync_review_feedback_gh.py verify-token <consumer owner/name> [<hstack owner/name>]``.

    Prints the token ``hstack_verify_token`` resolves (nothing when none is needed) for
    ``pr-finish-sync-redirect-merge.sh`` to export as ``HSTACK_REVIEW_VERIFY_TOKEN``. Exit 1, with the reason on
    stderr and nothing on stdout, when the hstack account cannot be resolved; exit 2 on a usage error.
    """
    if len(argv) not in (2, 3) or argv[0] != "verify-token":
        print("usage: sync_review_feedback_gh.py verify-token <consumer owner/name> [<hstack owner/name>]",
              file=sys.stderr)
        return 2
    try:
        token = hstack_verify_token(*argv[1:])
    except (RuntimeError, GhAccountPinError) as exc:
        print(f"sync_review_feedback_gh: {exc}", file=sys.stderr)
        return 1
    if token:
        print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
