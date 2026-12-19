"""What a storage engine must be able to do, and a fake that does it in memory.

The sync agent moves bytes; it knows nothing about Postgres or SQLite. Every
engine-specific act is behind this interface, and the agent may call only the
verbs below — which is what keeps rule 6 of the design honest: **the agent never
promotes, demotes or force-takes.** ``promote``/``demote`` exist here because C2's
role changes need them and a human drives those; the agent's tick loop calls
``sync``, ``position`` and ``seed`` and nothing else. A test asserts that.

WHY THE FAKE SHIPS INSTEAD OF LIVING IN THE TESTS
-------------------------------------------------
C4 (SQLite) and C5 (Postgres) each implement this interface, and the question
"did I implement it correctly" needs an answer that is not "my own tests pass".
``FakeAdapter`` is the reference: it is the smallest thing that satisfies every
rule, and the conformance tests run against it, so a real adapter can be run
against the same tests. A fake that lives in one test file cannot do that.

WHAT AN ADAPTER MAY NOT DO
--------------------------
Raise anything but :class:`AdapterError`. The agent's whole contract is that a
failure names the dataset, the direction, the adapter and the underlying
command's stderr; an adapter that lets a bare ``OSError`` out has thrown away
three of those four. The agent catches ``AdapterError`` and nothing else, so a
stray exception crashes the tick loudly rather than being folded into a generic
"sync failed" that hides which engine broke.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


class AdapterError(Exception):
    """A failure an adapter is expected to produce, carrying what broke.

    ``stderr`` is the underlying command's own output, verbatim. It is a separate
    field rather than folded into the message because the agent puts it into
    ``status.json`` unaltered, and a caller that has to re-parse a sentence to
    find it will eventually parse it wrong.
    """

    def __init__(self, message: str, *, stderr: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.stderr = stderr


@dataclass(frozen=True)
class Transfer:
    """What one ``sync`` or ``seed`` moved.

    ``bytes_moved`` is what the budget counts, so it must be what actually
    crossed the link — not the dataset's size. An adapter that skips an unchanged
    dataset reports zero and says so in ``detail``.
    """

    bytes_moved: int
    position: str
    detail: str = ""


class Adapter(Protocol):
    """One storage engine, as the agent sees it.

    Every method may raise :class:`AdapterError` and nothing else.
    """

    engine: str

    @property
    def seeded(self) -> bool:
        """Whether a full copy has already happened, READ FROM WHERE THE COPY LIVES.

        A field an adapter sets to ``True`` at construction answered "seeded" for
        a laptop with an empty data directory, so the planner never took the seed
        branch and the metered refusal never fired for either real engine (review
        of hstack#1774, round 2). Each engine answers from disk instead.
        """
        ...

    def position(self, dataset: str) -> str:
        """Where this host's copy IS — an LSN, a content hash, a mtime.

        Compared for equality only. "Caught up" is then a fact rather than a
        hope, which is the reason it is a position and not a boolean.
        """

    def seed(self, dataset: str, *, allow_full: bool, direction: str) -> Transfer:
        """The first, full copy, in the direction the lease implies. Refuses when ``allow_full`` is false.

        The flag is how a metered host declines a base backup it cannot afford;
        the adapter must refuse rather than the caller merely not asking, so the
        refusal is reported the same way as every other one.
        """

    def estimate_bytes(self, dataset: str, *, direction: str, seeding: bool) -> int | None:
        """Roughly what the next transfer would cost, or ``None`` if unknowable.

        The budget exists to bound a transfer, and a bound that can only be
        checked AFTER the bytes have moved is not one. ``None`` is an honest
        answer — an engine that cannot cheaply size the next move says so, and
        the planner then admits the transfer rather than inventing a number,
        because refusing on an unknown would stop replicating altogether.
        """

    def sync(self, dataset: str, *, direction: str) -> Transfer:
        """Move the incremental difference. ``direction`` is ``push`` or ``pull``.

        The adapter does NOT consult the lease. It is told a direction and moves
        bytes that way; deciding the direction is the agent's job, and splitting
        those two is what makes "never sync against the lease" testable.
        """

    def quiesce(self, dataset: str) -> None:
        """Stop accepting writes, durably, so a handoff can be consistent."""

    def promote(self, dataset: str) -> None:
        """Make this host's copy writable. NEVER called by the agent."""

    def demote(self, dataset: str) -> object:
        """Make this host's copy read-only. NEVER called by the agent."""

    def export_divergence(self, dataset: str) -> str:
        """Copy this host's version aside before anything overwrites it.

        Returns the path, which is printed. NEVER called by the agent.
        """


@dataclass
class FakeAdapter:
    """An in-memory adapter that obeys every rule, for tests and conformance.

    It models the only things the loop can observe: a position that changes when
    bytes move, a byte cost per sync, and a failure that can be switched on to
    stand for "the link is down" — because rule 1 says connectivity is discovered
    by TRYING, so a link failure and an engine failure reach the agent through
    exactly the same door.
    """

    engine: str = "fake"
    seeded: bool = False
    positions: dict[str, str] = field(default_factory=dict)
    bytes_per_sync: int = 100
    seed_bytes: int = 10_000
    # Set to a message to make the next call fail. This is how a test says "the
    # peer is unreachable" without a network.
    fail_with: str | None = None
    fail_stderr: str = ""
    calls: list[str] = field(default_factory=list)

    def _maybe_fail(self, what: str) -> None:
        self.calls.append(what)
        if self.fail_with is not None:
            raise AdapterError(self.fail_with, stderr=self.fail_stderr)

    def position(self, dataset: str) -> str:
        self._maybe_fail(f"position:{dataset}")
        return self.positions.get(dataset, "empty")

    def seed(self, dataset: str, *, allow_full: bool, direction: str = "push") -> Transfer:
        self._maybe_fail(f"seed:{dataset}:{direction}")
        if not allow_full:
            raise AdapterError(
                f"a full seed of {dataset!r} was refused: this host is marked metered and "
                f"the seed was not explicitly allowed. Re-run with the seed permitted, or "
                f"clear the metered flag while on a connection that can afford it."
            )
        self.seeded = True
        self.positions[dataset] = "seeded"
        return Transfer(bytes_moved=self.seed_bytes, position="seeded", detail="full seed")

    def estimate_bytes(self, dataset: str, *, direction: str, seeding: bool) -> int | None:
        return self.seed_bytes if seeding else self.bytes_per_sync

    def sync(self, dataset: str, *, direction: str) -> Transfer:
        self._maybe_fail(f"sync:{dataset}:{direction}")
        moved = self.bytes_per_sync
        self.positions[dataset] = f"{direction}:{len(self.calls)}"
        return Transfer(bytes_moved=moved, position=self.positions[dataset])

    def quiesce(self, dataset: str) -> None:
        self._maybe_fail(f"quiesce:{dataset}")

    def promote(self, dataset: str) -> None:
        self._maybe_fail(f"promote:{dataset}")

    def demote(self, dataset: str) -> None:
        self._maybe_fail(f"demote:{dataset}")

    def export_divergence(self, dataset: str) -> str:
        self._maybe_fail(f"export:{dataset}")
        return f"/dev/null/{dataset}"


# Engine name -> a BUILDER that takes the dataset's options, not a class.
#
# This held classes and called them with no arguments, which works only for the
# fake: `SqliteAdapter` needs two roots and `PostgresAdapter` four connection
# facts, so resolving either raised `TypeError` (round 1 of hstack#1774). An
# adapter is configured per dataset, so the registry has to accept that
# configuration — a registry that can only build the thing that needs nothing is
# a registry for tests.
#
# `options` is the dataset's own block from `.hstack.yaml`, passed through
# untouched: the agent must not learn what a conninfo or a sidecar is, which is
# the whole point of there being an adapter at all.
#
# TYPED AS `Adapter`, not `object`: every caller then suppressed the checker at
# the call site instead of the boundary being typed once (round 2 of #1774).
Builder = Callable[[str, Mapping[str, object]], "Adapter"]
_REGISTRY: dict[str, Builder] = {"fake": lambda dataset, options: FakeAdapter()}


def register(engine: str, builder: Builder) -> None:
    if engine in _REGISTRY:
        raise AdapterError(
            f"engine {engine!r} is already registered; two adapters for one engine would "
            f"make which one runs depend on import order."
        )
    _REGISTRY[engine] = builder


def adapter_for(engine: str, options: Mapping[str, object] | None = None, dataset: str = "") -> Adapter:
    if engine not in _REGISTRY:
        known = ", ".join(sorted(_REGISTRY)) or "none"
        raise AdapterError(
            f"no adapter is registered for engine {engine!r} (registered: {known}). A dataset "
            f"naming an unknown engine is a configuration error, not a dataset to skip."
        )
    return _REGISTRY[engine](dataset, options or {})


# ONE divergence root for every engine. The Postgres half used `~/.hstack/divergence`
# while SQLite, the changelog and a dead constant beside it said `db-divergence`,
# and a test that patched the dead one wrote into the runner's real HOME (round 2
# of hstack#1774). Every export goes through `divergence_dir`, which reads this.
DIVERGENCE_ROOT = "~/.hstack/db-divergence"


def divergence_dir(dataset: str) -> Path:
    """Where an export of ``dataset`` lands, created; the one reader of the root."""
    destination = Path(DIVERGENCE_ROOT).expanduser() / dataset
    destination.mkdir(parents=True, exist_ok=True)
    return destination


def require_option(options: Mapping[str, object], name: str, engine: str) -> str:
    """One required setting, or a refusal naming the engine that wanted it.

    A missing path or conninfo must not surface as a `TypeError` deep inside an
    adapter's constructor; the dataset's config is where it is wrong.
    """
    value = options.get(name)
    if not isinstance(value, str) or not value:
        raise AdapterError(
            f"the {engine} adapter needs `{name}` in this dataset's `options` block and it is "
            f"missing or not a string (got {value!r}). Add it to the dataset in .hstack.yaml."
        )
    return value


def run_command(argv: list[str], *, what: str, timeout: int = 3600) -> str:
    """One external command, whose stderr is KEPT.

    Not-listening, cannot-log-in and disk-full are three different operator
    actions, and discarding stderr would collapse them into one sentence.

    It lives HERE, with the interface, because it is engine-agnostic and both
    halves of the Postgres adapter need it — and this module imports neither of
    them, so it is the one place they can share without a cycle.
    """
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise AdapterError(f"could not run {what}: {error}", stderr=str(error)) from error
    if result.returncode != 0:
        raise AdapterError(
            f"{what} failed (exit {result.returncode})", stderr=result.stderr.strip()
        )
    return result.stdout.strip()
