"""Section ``ci``: does the pool scaler's GitHub App reach every pool member (hstack#4715 P4, hstack#4366).

The scaler makes its GitHub calls with the App's installation token. One installation serves one OWNER: the
installation ``linux_runners.github_app.installation_id`` covers the owner of the scaler's own repository, and
``github_app.installations`` adds one per other owner. A tick skips, by name, every member whose owner has no
installation (``hcloud_ci_scaler_identity.member_coverage``), so that member's queued jobs get no box.

This row applies the same rule to the same declaration, rendered into the board config as ``pool_app_coverage``
(``repo``, ``members``, ``app``, ``installation_owners``) from ``.hstack.yaml``; it reads no credential and calls no
GitHub endpoint, so it never sees a token:

* FAIL: a member whose owner has no installation, named;
* PASS: every member's owner is covered (or no ``github_app`` is declared, so the login's own token serves all);
* NA: no pool is declared;
* UNKNOWN: the rendered declaration cannot be read (the row names the key and the defect).

Which repositories an installation SELECTS is GitHub's state, readable only with the App's own token: a member
whose owner is covered but whose repository is not selected fails the scaler's own member read, which
``ci_pool_queue_wait`` and the scaler's log show.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from check_platform.context import Context, guarded
from check_platform.rows import MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_app_coverage"
KEY = "pool_app_coverage"
TARGET = "every linux_runners.pool member's owner has an installation of the scaler's GitHub App"
#: The pool's repository syntax, ``hstack.linux_pool_policy._REPO_RE``: a declaration the policy would refuse is
#: never graded here (hstack#5241: a bare owner such as ``acme`` passed as a covered member).
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class Coverage:
    """The rendered declaration: the scaler's repository, the members, and the App's installation owners."""

    repo: str
    members: tuple[str, ...]
    app: bool
    installation_owners: tuple[str, ...]


def _texts(node: dict[str, object], key: str) -> tuple[str, ...]:
    value = node.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{key} must be a list of non-empty strings, got {value!r}"[:300])
    return tuple(str(item) for item in value)


def parse(raw: object) -> Coverage:
    """The board config's ``pool_app_coverage`` object; a misshapen one raises naming the key."""
    try:
        if not isinstance(raw, dict):
            raise ValueError(f"expected an object, got {type(raw).__name__}")
        repo, app = raw.get("repo"), raw.get("app")
        if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo) or not isinstance(app, bool):
            raise ValueError(f"repo must be owner/name and app a boolean, got {repo!r} and {app!r}")
        members = _texts(raw, "members")
        if not members:
            raise ValueError("members must list at least one owner/name repository, got none")
        for member in members:
            if not _REPO_RE.fullmatch(member):
                raise ValueError(f"members entry must be owner/name, got {member!r}"[:300])
        return Coverage(repo, members, app, _texts(raw, "installation_owners"))
    except ValueError as exc:
        raise MeasureError(f"read the board config's {KEY}", f"{KEY}: {type(exc).__name__}: {exc}") from exc


def uncovered(coverage: Coverage) -> tuple[str, ...]:
    """The members the scaler's tick would skip: owner neither the scaler's own nor an installation's."""
    if not coverage.app:
        return ()
    covered = {coverage.repo.partition("/")[0].lower(), *(owner.lower() for owner in coverage.installation_owners)}
    return tuple(member for member in coverage.members if member.partition("/")[0].lower() not in covered)


def _row(raw: object) -> Row:
    coverage = parse(raw)
    evidence = (f"board config {KEY}: scaler repo {coverage.repo}, App installation owners "
                f"{', '.join(coverage.installation_owners) or 'none beyond the scaler repo owner'}",)
    missing = uncovered(coverage)
    if missing:
        return Row(ROW, SECTION, Status.FAIL, f"{len(missing)} of {len(coverage.members)} member(s) outside the App's "
                                              f"installations: {', '.join(missing)}", TARGET, evidence,
                   action="install the App on each named member's owner and add its id under "
                          "linux_runners.github_app.installations; until then each tick skips the member")
    how = "every owner has an installation" if coverage.app else "no github_app: the login's token serves all"
    return Row(ROW, SECTION, Status.PASS, f"{len(coverage.members)} member(s) covered; {how}", TARGET, evidence)


def collect(ctx: Context) -> list[Row]:
    raw = ctx.board.pool_app_coverage
    if raw is None:
        return [Row(ROW, SECTION, Status.NA, "no pool declared: linux_runners.pool is unset", "no target")]
    return guarded(ROW, SECTION, TARGET, lambda: _row(raw))
