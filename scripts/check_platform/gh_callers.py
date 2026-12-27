"""Section ``host``: who spent this host's GitHub REST calls over the last hour (hstack#4872).

One account's REST bucket (5,000 calls an hour) is shared by every session, janitor, scaler and waiter that runs
``gh`` as that account, and on 2026-11-25 it reached 0 twice. The ``gh`` safety wrapper appends one line per call
to an hourly ledger (``.safety-hooks/bin/gh_quota_ledger.py``) in ``HSTACK_GH_QUOTA_DIR``, else the wrapper's
``gh-quota`` cache folder (``ledger_dir``, the same rule as ``gh_quota_floor.quota_root``). This row sums the last
hour by caller (``HSTACK_GH_CALLER``, else the launchd job, else the parent script) and names the top ``TOP_CALLERS``
with their share of the calls that reached GitHub. A call answered from the wrapper's cache (``hit-floor``: no request;
``hit-304``: a conditional request GitHub does not count), a call whose conditional request GitHub answered 304
(``revalidated_304``, kept apart from ``cache`` so a ``damaged`` outcome keeps its diagnosis and is still free), a
``gh api --include`` read whose own conditional request GitHub answered 304 (``http_status``, hstack#6796),
a refused call, a GraphQL call (its own bucket, the ``pr`` and ``issue`` reads of ``GRAPHQL_READS`` included, under
their ``ls`` aliases too), a ``rate_limit`` read (free) and a local ``gh auth token`` read (``LOCAL_COMMANDS``, no
request) are not spent. A paginated read is one ledger line
however many pages it sent: it counts its ``requests`` when the wrapper counted them (``gh_quota_pages.py``), else
``PAGINATED_CALLS`` calls, a stated weight, and the value names how many such lines its total holds (hstack#4974).

Each user login has an allowance of its own, so each is graded alone (2026-12-25), by the name its lines carry
(``bucket``) and the quota reading kept under that name (``gh_logins``). The row WARNs when one caller made more than
``HSTACK_GH_CALLER_WARN_SHARE`` (default ``WARN_SHARE``) of a login's calls AND that login used more than ``WARN_USE``
of its hourly allowance: that caller is what to slow down first. A login one script has to itself always reads 100 %,
which costs nobody anything while the login has room. The value names every login's biggest callers either way. A
login whose allowance is not known, and the calls that name no login, are said and never graded on a guess.
No ledger file reads UNMEASURED (the wrapper never recorded on this host); an hour with no spent call reads NA. A
damaged ledger line is UNKNOWN, because the shares would be incomplete.

Only calls made on a USER token spend the account's 5,000/h bucket (hstack#5526): on 2026-11-30 a measurement read
~2,900 calls/h of the two CI scalers as user spend, though both run on a GitHub App installation with its own bucket.
Each ledger line names its ``credential`` (``user``, ``app_installation`` or ``unknown``, from the token's documented
prefix); the shares and the totals count ``user`` calls only, and the value names the App installation
and the ``unknown`` calls on their own, never folded into either. A line written before the field reads ``unknown``.

The board's own calls (``BOARD_CALLER``) are shown in the value but left out of the shares and of the
totals (hstack#5396): the post-merge sequence runs the board after every merge, so two merges in one
hour made the board the top caller of a host where nothing polls.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from typing import NamedTuple

from check_platform.context import Context, guarded
from check_platform.gh_logins import one_allowance, readings
from check_platform.rows import MeasureError, Row, Status

SECTION = "host"
PLACE = 30
ROW = "host_gh_callers"
WINDOW_SECONDS = 3600
TOP_CALLERS = 5
WARN_SHARE = 0.5
#: Up to this part of its hourly allowance a login has room, whoever made its calls.
WARN_USE = 0.5
#: Cache outcomes that sent nothing GitHub counts (``hit-floor``: no request; ``hit-304``: a free revalidation).
FREE_OUTCOMES = frozenset({"hit-floor", "hit-304", "hit-porcelain"})
#: Endpoints outside the REST core bucket: GraphQL has its own, and ``rate_limit`` is free (hstack#4879).
FREE_ENDPOINTS = frozenset({"graphql", "rate_limit"})
#: The ONE table of how gh reaches GitHub per metered command (hstack#4879). ``gh api`` is judged by its endpoint
#: (``FREE_ENDPOINTS``). For ``pr`` and ``issue`` the reads listed here go over GraphQL (gh's PR and issue finders,
#: lists, checks and status). Every other subcommand of those groups, and every ``run``, ``workflow``, ``release``,
#: ``cache`` and ``variable`` subcommand, counts as REST. A GraphQL write is counted as REST too, because some of them
#: also send REST calls (``pr merge --delete-branch``), so the share errs high, never low.
GRAPHQL_READS: dict[str, frozenset[str]] = {
    "pr": frozenset({"view", "list", "checks", "status"}),
    "issue": frozenset({"view", "list", "status"}),
}
#: Commands gh answers from its own configuration, with no request at all (2026-12-09: ~2,300 ``auth token`` lines a
#: day were ranked as REST calls). ``auth status`` sends one, so it is not listed.
LOCAL_COMMANDS = frozenset({"auth token"})
#: The fields ``spent`` and ``by_login`` read: every ledger line has carried them since hstack#4183.
RECORD_FIELDS = (("caller", str), ("refused", bool), ("endpoint", str), ("command", str))
#: Read when present: lines written before the ETag cache (hstack#4211) have no ``cache``, and lines written before
#: hstack#5153 have no ``revalidated_304``, and only a ``--include`` read has ``http_status`` (hstack#6796). A line
#: without ``paginated`` is one call. ``stopped_mid_run`` is on a read the floor stopped after it was sent.
OPTIONAL_FIELDS = (("cache", str), ("revalidated_304", bool), ("paginated", bool), ("credential", str),
                   ("http_status", int), ("stopped_mid_run", bool), ("requests", int), ("bucket", str))
#: The status GitHub answers a conditional request with when nothing changed; it does not count it (hstack#6796).
NOT_MODIFIED = 304
#: The token classes a ledger line names (``gh_quota_argv.CREDENTIAL_CLASSES``); only ``USER`` spends the user bucket.
CREDENTIALS = ("user", "app_installation", "unknown")
USER = "user"
#: The calls one paginated line counts as when the wrapper did not count its pages (a critical read, an older line;
#: hstack#4974): ``--paginate`` is asked for an answer expected to span pages, the fewest of which is 2. A read whose
#: answer fit one page counts one call high and a longer walk still counts low; the value says how many lines carry
#: the weight, so a reader can see how much of a share rests on it.
PAGINATED_CALLS = 2
#: The caller name the board's own gh calls carry (``cli.main`` sets ``HSTACK_GH_CALLER``, hstack#5396). The board
#: runs on demand, after every merge in the post-merge sequence, so it is shown in the row but never graded: two
#: merges in one hour made its own ~130-call runs the "top caller" of a host where nothing polls.
BOARD_CALLER = "check-platform"
#: The parent-script label a board run was recorded under before it named itself (``gh_quota_ledger.caller``).
LEGACY_BOARD_SUFFIX = "check_platform.cli"


def ledger_dir(env: Mapping[str, str], home: Path) -> Path:
    """The wrapper's ledger directory, by the same rule as ``gh_quota_floor.quota_root``."""
    if env.get("HSTACK_GH_QUOTA_DIR"):
        return Path(env["HSTACK_GH_QUOTA_DIR"])
    cache = env.get("XDG_CACHE_HOME") or str(home / ".cache")
    return Path(cache) / "hstack" / "gh-quota"


def warn_share(env: Mapping[str, str]) -> float:
    """``HSTACK_GH_CALLER_WARN_SHARE`` as a fraction in (0, 1], else ``WARN_SHARE``; a bad value raises naming it."""
    raw = env.get("HSTACK_GH_CALLER_WARN_SHARE", "").strip()
    if not raw:
        return WARN_SHARE
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if not 0 < value <= 1:
        raise MeasureError("read HSTACK_GH_CALLER_WARN_SHARE", f"expected a fraction in (0, 1], got {raw!r}")
    return value


def outside_rest(command: str, endpoint: str) -> bool:
    """Whether gh reached GitHub outside the REST core bucket for ``command`` (``GRAPHQL_READS``), or not at all
    (``LOCAL_COMMANDS``)."""
    if command in LOCAL_COMMANDS:
        return True
    group, _, verb = command.partition(" ")
    verb = "list" if verb == "ls" else verb  # gh runs one command for ``pr ls`` and ``pr list``, ``issue`` alike
    return endpoint in FREE_ENDPOINTS or verb in GRAPHQL_READS.get(group, frozenset())


def served_free(row: Mapping[str, object]) -> bool:
    """Whether the wrapper answered the call from its cache, or GitHub answered a conditional request with a 304: the
    wrapper's own (``revalidated_304``) or the caller's, seen on a ``--include`` read (``http_status``)."""
    return (row.get("revalidated_304") is True or str(row.get("cache", "bypass")) in FREE_OUTCOMES
            or row.get("http_status") == NOT_MODIFIED)


def spent(row: Mapping[str, object]) -> bool:
    """Whether a ledger line is a REST call GitHub counted against the bucket."""
    return (not row.get("refused") and not served_free(row)
            and not outside_rest(str(row.get("command", "")), str(row.get("endpoint", ""))))


def read_calls(paths: list[Path], since: float) -> list[dict[str, object]]:
    """Every ledger line at or after ``since``; a damaged line raises naming ``<file>:<line>``."""
    calls: list[dict[str, object]] = []
    for path in paths:
        if path.stat().st_mtime < since:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise MeasureError(f"read {path}", f"{path.name}:{number} is not JSON ({exc})") from exc
            if not isinstance(row, dict) or not isinstance(row.get("t"), (int, float)):
                raise MeasureError(f"read {path}", f"{path.name}:{number} is not a call record (no numeric 't')")
            if float(row["t"]) >= since:
                calls.append(_checked(row, f"{path.name}:{number}", path))
    return calls


def _checked(row: dict[str, object], where: str, path: Path) -> dict[str, object]:
    """``row``, once it has every field that attributes and classifies it; a truncated record raises (#4879)."""
    present = [(field, expected) for field, expected in OPTIONAL_FIELDS if field in row]
    for field, expected in (*RECORD_FIELDS, *present):
        if not isinstance(row.get(field), expected) or (expected is int and isinstance(row.get(field), bool)):
            raise MeasureError(f"read {path}", f"{where} is not a call record ({field!r} is not a {expected.__name__})")
    if credential(row) not in CREDENTIALS:
        raise MeasureError(f"read {path}", f"{where} names a credential outside {CREDENTIALS}")
    return row


def credential(row: Mapping[str, object]) -> str:
    """The token class a line names; a line written before hstack#5526 reads ``unknown``, never ``user``."""
    return str(row.get("credential", "unknown"))


def user_spent(row: Mapping[str, object]) -> bool:
    """Whether a line spent the USER bucket: a :func:`spent` call made on a user token."""
    return spent(row) and credential(row) == USER


def weight(row: Mapping[str, object]) -> int:
    """The calls one ledger line counts as: the ``requests`` it sent when the wrapper counted them, else
    :data:`PAGINATED_CALLS` for a paginated read, else 1."""
    sent = row.get("requests")
    if isinstance(sent, int) and sent > 0:
        return sent
    return PAGINATED_CALLS if row.get("paginated") is True else 1


def uncounted(row: Mapping[str, object]) -> bool:
    """Whether a paginated line rests on the stated weight, its pages not counted."""
    return row.get("paginated") is True and not row.get("requests")


def declare_board_caller(env: MutableMapping[str, str]) -> None:
    """Name the gh calls of this process ``BOARD_CALLER``; a caller name the parent already set wins."""
    env.setdefault("HSTACK_GH_CALLER", BOARD_CALLER)


def is_board(caller: str) -> bool:
    """Whether a ledger caller is the board itself: its declared name, or the label older board runs carried."""
    return caller == BOARD_CALLER or caller.endswith(LEGACY_BOARD_SUFFIX)


def board_calls(calls: list[dict[str, object]]) -> int:
    """The spent calls the board itself made, counted like :func:`by_login` counts any other caller."""
    return sum(weight(call) for call in calls if user_spent(call) and is_board(str(call.get("caller", "?"))))


def other_buckets(calls: list[dict[str, object]]) -> str:
    """The spent calls NOT made on a user token, each class named apart (``""`` when there are none)."""
    counts: Counter[str] = Counter()
    for call in calls:
        if spent(call) and credential(call) != USER:
            counts[credential(call)] += weight(call)
    parts = [f"{counts[name]} {label}" for name, label in (
        ("app_installation", "on a GitHub App installation (its own bucket)"),
        ("unknown", "on an unknown credential (no credential field, or an unclassified token)")) if counts[name]]
    return f"; not counted against the user bucket: {', '.join(parts)}" if parts else ""


class Login(NamedTuple):
    """One user login's hour. ``name`` is empty for the calls that name none, ``limit`` None when it is not known."""

    name: str
    limit: int | None
    callers: list[tuple[str, int]]  # most calls first

    @property
    def total(self) -> int:
        return sum(count for _, count in self.callers)

    def drained_by_one(self, share: float) -> bool:
        """Whether the login used over ``WARN_USE`` of its allowance and one caller made over ``share`` of its calls."""
        return self.limit is not None and self.total > WARN_USE * self.limit and self.callers[0][1] / self.total > share

    def text(self) -> str:
        """The login's part of the value: its calls against its allowance, then its biggest callers."""
        lead = f"login {self.name} {self.total}"
        if not self.name:
            lead = f"{self.total} calls that name no login"
        elif self.limit is None:
            lead += " calls, its allowance is not known"
        else:
            lead += f" of {self.limit} ({self.total / self.limit:.0%})"
        return f"{lead}: " + ", ".join(f"{caller} {count} ({count / self.total:.0%})"
                                        for caller, count in self.callers[:TOP_CALLERS])


def by_login(calls: list[dict[str, object]], root: Path) -> list[Login]:
    """Each user login's hour, most calls first; the names that refill together are one login. A paginated line counts
    :func:`weight` calls. Only :func:`user_spent` calls count, and the board's own (:func:`is_board`) are left out:
    :func:`board_calls` counts them for display."""
    graded = [call for call in calls if user_spent(call) and not is_board(str(call.get("caller", "?")))]
    # A token only the board used is graded on no call, but it may be the one that knows its account's limit.
    used = {str(call.get("bucket", "")) for call in calls if user_spent(call)}
    known, _ = readings(root, ROW)  # one that could not be read is a login whose allowance the value calls unknown
    found = {name: reading for name, reading in known.items() if name in used}
    stands = one_allowance(found)
    limits: dict[str, int] = {}
    for name, reading in found.items():  # one token of an account may have no limit where another one has it
        if reading.limit is not None:
            limits[stands[name]] = max(limits.get(stands[name], 0), reading.limit)
    counts: dict[str, Counter[str]] = {}
    for call in graded:
        name = str(call.get("bucket", ""))
        counts.setdefault(stands.get(name, name), Counter())[str(call.get("caller", "?"))] += weight(call)
    logins = [Login(name, limits.get(name), sorted(spenders.items(), key=lambda item: (-item[1], item[0])))
              for name, spenders in counts.items()]
    return sorted(logins, key=lambda login: (-login.total, login.name))


def _value(calls: list[dict[str, object]], logins: list[Login], cached: int) -> str:
    """The row value: the graded total, the paginated reads it weighs, the cache hits and each login's callers."""
    paged = sum(1 for call in calls if user_spent(call) and uncounted(call) and not is_board(str(call.get("caller"))))
    note = f" ({paged} paginated reads counted as {PAGINATED_CALLS} calls each)" if paged else ""
    return f"{sum(login.total for login in logins)} calls/h{note}, {cached} from cache; " + "; ".join(
        login.text() for login in logins)


def _action(login: Login) -> str:
    caller, count = login.callers[0]
    return (f"{caller} spent {count} of {login.total} REST calls of login {login.name} this hour "
            f"({count / login.total:.0%}), which has {login.limit} an hour")


def _row(ctx: Context, root: Path, share: float, target: str) -> Row:
    evidence = (str(root),)
    # The quota floor creates the directory for its readings even while HSTACK_GH_LEDGER=0 writes no ledger.
    paths = sorted(root.glob("ledger-*.jsonl")) if root.is_dir() else []
    if not paths:
        return Row(ROW, SECTION, Status.UNMEASURED, f"no gh call ledger at {root}", target, evidence,
                   action="the gh safety wrapper writes it on every REST call: run `hstack shell-install` so `gh` "
                          "resolves to .safety-hooks/bin/gh, or point HSTACK_GH_QUOTA_DIR at the ledger")
    calls = read_calls(paths, ctx.now.timestamp() - WINDOW_SECONDS)
    logins, cached = by_login(calls, root), sum(1 for call in calls if served_free(call))
    board = board_calls(calls)
    own = (f"; the board itself {board} (not graded)" if board else "") + other_buckets(calls)
    if not logins:
        # An hour of board, App or unknown-credential calls only is NA too, and says that calls were spent but none
        # was graded (#5791 review): ``own`` names them.
        lead = "no graded REST call reached GitHub" if own else "no REST call reached GitHub"
        return Row(ROW, SECTION, Status.NA, f"{lead} in the last hour ({cached} served from "
                                            f"the wrapper's cache){own}", target, evidence)
    value = _value(calls, logins, cached) + own
    drained = [login for login in logins if login.drained_by_one(share)]
    if not drained:
        return Row(ROW, SECTION, Status.PASS, value, target, evidence)
    return Row(ROW, SECTION, Status.WARN, value, target, evidence,
               action=_action(drained[0]) + ": slow its polling "
                      "to 60-120 s, give it HSTACK_GH_CALLER and the poll floor (an identical GET within 60 s is "
                      "free), or move it to a conditional read; `python3 .safety-hooks/bin/gh_quota_ledger.py "
                      "report` lists its classes")


def collect(ctx: Context, env: Mapping[str, str] | None = None) -> list[Row]:
    env = os.environ if env is None else env
    target = (f"no caller above {WARN_SHARE:.0%} of the REST calls of a user login that used over {WARN_USE:.0%} of "
              "its hourly allowance (HSTACK_GH_CALLER_WARN_SHARE overrides the share)")
    return guarded(ROW, SECTION, target, lambda: _row(ctx, ledger_dir(env, ctx.home), warn_share(env), target))
