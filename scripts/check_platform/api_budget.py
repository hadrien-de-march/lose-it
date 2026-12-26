"""The board's GitHub call budget: admission ceilings, per-scope call counts, one door (loseit-reference-2026-12 row a37).

A board run must not spend the account's REST bucket (5,000 calls an hour, shared with every session, janitor and
scaler) or its GraphQL bucket without bound. :func:`budgeted_runner` wraps the ``gh`` runner of the board's reader, so
EVERY call (the reader's own, an owner's, a reused helper that takes the reader's runner) is charged BEFORE it is
sent. A call that would pass the run's ceiling is not sent: it raises a :class:`MeasureError` naming the resource, the
ceiling and the scope, so the row reads UNKNOWN with a cause and the run never burns the quota. A cache hit never
reaches the runner, so it spends nothing; a ceiling never turns missing proof into PASS.

* Ceilings are :data:`CORE_BOARD_CALLS` REST calls and :data:`GRAPHQL_BOARD_POINTS` GraphQL points per run. They are
  the host's to tune through ``HSTACK_BOARD_CORE_CALLS`` and ``HSTACK_BOARD_GRAPHQL_POINTS`` (a positive integer;
  anything else raises, never falls back).
* A scope (:meth:`CallBudget.allowance`) may hold its OWN allowance of one resource, so one hungry section cannot
  starve the rest: what it reads is charged to it, never to the board's ceiling.
* The per-scope ledger (:attr:`CallBudget.by_scope`) counts every call that was sent, per scope and resource. It is
  the board's own view, beside the ``gh`` wrapper's account-wide per-caller ledger (``host_gh_callers`` row, which
  names this board as :data:`~check_platform.gh_callers.BOARD_CALLER`): the board never keeps a second account-wide
  ledger. Beside it, :attr:`CallBudget.ledger` books each sent and each refused read on the board section that made
  it (``api_ledger.py``), which the ``api_board_ceiling`` row reads.
* GraphQL cost is :func:`graphql_points`, GitHub's connection-request cost rounded UP. A query whose pagination the
  parser cannot prove (a variable bound, unbalanced braces) is charged :data:`UNPROVABLE_POINTS`, never refused:
  the board's existing queries paginate by variable, and refusing them would blind the reviews rows.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from typing import Final
from weakref import WeakKeyDictionary

from check_platform.api_ledger import SpendLedger
from check_platform.rows import MeasureError, Row

# UNVALIDATED: board budget choice. One board run reads at most MAX_LIVE_CALLS (400) job and listing pages in the pool
# tier rows plus the section reads; 1,200 admits a cold cache with room, and a warm run spends a small fraction.
CORE_BOARD_CALLS: Final = 1200
# UNVALIDATED: board budget choice. The reviews rows read one listing plus one query per uncached merged PR.
GRAPHQL_BOARD_POINTS: Final = 400
#: What a GraphQL query with unprovable pagination is charged: one point, GitHub's floor for a connection request.
UNPROVABLE_POINTS: Final = 1
CORE_ENV: Final = "HSTACK_BOARD_CORE_CALLS"
GRAPHQL_ENV: Final = "HSTACK_BOARD_GRAPHQL_POINTS"
BOARD_SCOPE: Final = "board"
RESOURCES: Final = ("core", "graphql")
#: ``gh`` subcommands that spend no GitHub request: a local credential read.
LOCAL_COMMANDS: Final = frozenset({"auth"})
#: ``gh run download`` reads the run's artifact listing, then the zip: two core calls.
RUN_DOWNLOAD_CALLS: Final = 2
_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|\.\.\.|[A-Za-z_][A-Za-z_0-9]*|[0-9]+|[^\s]')
_QUERY_FIELD = re.compile(r"^query=(.*)$", re.DOTALL)
Proc = subprocess.CompletedProcess[str]
Runner = Callable[[Sequence[str]], Proc]


def graphql_points(query: str) -> int:
    """GitHub's connection-request cost of ``query``, rounded UP; nested fanouts multiply.

    A pagination bound that is not one literal 1..100 per connection, or unbalanced braces, raises ``ValueError``
    (the caller decides what an unprovable query costs).
    """
    tokens = _TOKEN.findall(query)
    multipliers, pending, requests, arguments = [1], 1, 0, 0
    for index, token in enumerate(tokens):
        if token == "(":
            arguments += 1
        elif token == ")":
            arguments -= 1
        elif (token in ("first", "last") and index + 2 < len(tokens) and tokens[index + 1] == ":"
              and (index == 0 or tokens[index - 1] != "$")):
            raw = tokens[index + 2]
            if not raw.isdigit() or not 1 <= int(raw) <= 100 or pending != 1:
                raise ValueError("GraphQL budget requires one literal pagination bound (1..100) per connection")
            requests += multipliers[-1]
            pending = int(raw)
        elif token == "{" and not arguments:
            multipliers.append(multipliers[-1] * pending)
            pending = 1
        elif token == "}" and not arguments:
            if len(multipliers) <= 1:
                raise ValueError("unbalanced GraphQL query for budget")
            multipliers.pop()
    if len(multipliers) != 1 or pending != 1 or arguments:
        raise ValueError("unbalanced GraphQL query for budget")
    return max(1, math.ceil(requests / 100))


def _ceiling(env: str, default: int) -> int:
    raw = os.environ.get(env)
    if raw is None:
        return default
    if not raw.isdigit() or int(raw) < 1:
        raise MeasureError("scripts/check-platform", f"{env}={raw!r} must be a positive integer (a call ceiling)")
    return int(raw)


@dataclass
class Allowance:
    """One scope's own admission of a resource and what the scope spent of it."""

    resource: str
    points: int
    scope: str
    spent: int = 0


class CallBudget:
    """One board run's ceilings and ledger. Not shared between runs."""

    def __init__(self, limits: Mapping[str, int] | None = None) -> None:
        self.limits: dict[str, int] = dict(limits) if limits is not None else {
            "core": _ceiling(CORE_ENV, CORE_BOARD_CALLS), "graphql": _ceiling(GRAPHQL_ENV, GRAPHQL_BOARD_POINTS)}
        #: Everything sent, per resource.
        self.spent = {resource: 0 for resource in RESOURCES}
        #: What reads inside an allowance spent: the board's ceiling does not count it.
        self.allowance_spent = {resource: 0 for resource in RESOURCES}
        #: The per-scope ledger: ``(scope, resource) -> calls or points sent``.
        self.by_scope: Counter[tuple[str, str]] = Counter()
        #: The per-section ledger, refusals included (``api_ledger.py``).
        self.ledger = SpendLedger()
        self._allowance: Allowance | None = None

    @property
    def scope(self) -> str:
        return BOARD_SCOPE if self._allowance is None else self._allowance.scope

    def charge(self, resource: str, count: int, what: str) -> None:
        """Admit ``count`` of ``resource`` before the call is sent; exhaustion raises, naming ``what``."""
        held = self._allowance
        own = held is not None and held.resource == resource
        if held is not None and own:
            if held.spent + count > held.points:
                self.ledger.refuse(resource, held.scope)
                raise MeasureError(what, f"{held.scope}'s own {resource} allowance of {held.points} is exhausted "
                                   f"({held.spent} spent this run); the call was not sent and what the scope read is "
                                   "cached, so a rerun continues from there")
            held.spent += count
            self.allowance_spent[resource] += count
        elif (used := self.spent[resource] - self.allowance_spent[resource]) + count > self.limits[resource]:
            self.ledger.refuse(resource)
            knob = CORE_ENV if resource == "core" else GRAPHQL_ENV
            raise MeasureError(what, f"declared {resource} API ceiling {self.limits[resource]} exhausted "
                               f"({used} spent, now in {self.scope}); the call was not sent, so the row stays "
                               f"UNKNOWN (raise {knob})")
        self.spent[resource] += count
        self.by_scope[(self.scope, resource)] += count
        self.ledger.spend(resource, count, own=own)

    @contextmanager
    def allowance(self, resource: str, points: int, scope: str) -> Iterator[None]:
        """Admit ``scope``'s reads of ``resource`` against its OWN allowance, not the board's ceiling."""
        if self._allowance is not None:
            raise RuntimeError(f"{scope} opened an allowance inside {self._allowance.scope}'s; they do not nest")
        self._allowance = Allowance(resource, points, scope)
        try:
            yield
        finally:
            self._allowance = None

    def snapshot(self) -> dict[str, object]:
        """The ledger as the ``--json`` document carries it."""
        by_scope = {f"{scope}/{resource}": count for (scope, resource), count in sorted(self.by_scope.items())}
        return {"spent": dict(self.spent), "limits": dict(self.limits), "by_scope": by_scope,
                "by_section": self.ledger.to_json()}


def cost_of(argv: Sequence[str]) -> tuple[str, int]:
    """``(resource, units)`` a ``gh`` call spends: GraphQL points, core calls, or ``("core", 0)`` for a local read."""
    words = [word for word in argv if not word.startswith("-")]
    if not words or words[0] in LOCAL_COMMANDS:
        return "core", 0
    if words[0] == "api" and len(words) > 1 and words[1] == "graphql":
        return "graphql", _query_points(argv)
    if words[0] == "run" and len(words) > 1 and words[1] == "download":
        return "core", RUN_DOWNLOAD_CALLS
    return "core", 1


def _query_points(argv: Sequence[str]) -> int:
    for field in argv:
        found = _QUERY_FIELD.match(field)
        if found:
            try:
                return graphql_points(found.group(1))
            except ValueError:
                return UNPROVABLE_POINTS
    return UNPROVABLE_POINTS


def budgeted_runner(inner: Runner, budget: CallBudget, *, on_refusal: Callable[[], None] | None = None) -> Runner:
    """``inner`` behind the budget: each call is charged before it is sent, a refused one never reaches ``inner``.

    ``on_refusal`` runs before a refusal is raised: a reader that counts a call before handing it to its runner takes
    the refused one back there, so its counter holds sent calls only.
    """

    def run(argv: Sequence[str]) -> Proc:
        resource, units = cost_of(argv)
        if units:
            try:
                budget.charge(resource, units, f"gh {' '.join(argv)[:160]}")
            except MeasureError:
                if on_refusal is not None:
                    on_refusal()
                raise
        return inner(argv)

    return run


_BUDGETS: WeakKeyDictionary[object, CallBudget] = WeakKeyDictionary()


def share(reader: object, budget: CallBudget) -> None:
    """Register ``budget`` as the run's budget of ``reader`` (the board's ``GhReader``), as ``gh_throttle.share``."""
    _BUDGETS[reader] = budget


def budget_of(reader: object) -> CallBudget | None:
    """The run's budget of ``reader``; ``None`` for a reader built without one (a test, a helper)."""
    return _BUDGETS.get(reader)


def snapshot_of(reader: object) -> dict[str, object]:
    """The ledger of ``reader``'s run for the ``--json`` document; empty for a reader built without a budget."""
    budget = budget_of(reader)
    return {} if budget is None else budget.snapshot()


def booked(reader: object, section: str) -> AbstractContextManager[None]:
    """Book the reads made inside on ``section`` of the run's ledger; a reader without a budget books none."""
    budget = budget_of(reader)
    return nullcontext() if budget is None else budget.ledger.booked(section)


def note_rows(reader: object, section: str, rows: Sequence[Row]) -> None:
    """Keep, in the run's ledger, which of ``section``'s rows quote a refused read."""
    budget = budget_of(reader)
    if budget is not None:
        budget.ledger.note_rows(section, rows)


def admit(reader: object, argv: Sequence[str]) -> None:
    """Charge a call an owner's runner is about to send (it does not pass the reader's runner) to the run's budget."""
    budget = budget_of(reader)
    resource, units = cost_of(argv)
    if budget is not None and units:
        budget.charge(resource, units, f"gh {' '.join(argv)[:160]}")
