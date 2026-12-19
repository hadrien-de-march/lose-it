"""May this process write this dataset right now? Answered from the lease.

This is the prompt that makes the rest of the design real. Without it the lease
is advisory, and an advisory lease is broken by the first tired evening — not
maliciously, just by opening the app on the wrong laptop.

FAIL CLOSED, AND WHY THAT IS NOT PARANOIA
------------------------------------------
An unreadable lease, an unknown host id, a missing config: every one of those
answers **no**. A guard that opens on error is not a guard, it is a guard-shaped
thing that stops working exactly when the system is in the state it was written
for — a half-configured host, a file that did not sync, a laptop restored from
backup. The failure it prevents (two writers, silently, for days) is unbounded;
the failure it causes (a refusal with a command to fix it) costs a minute.

...AND WHY IT STILL HAS AN ESCAPE HATCH
---------------------------------------
One env flag, loud and documented. A guard with no override gets deleted
wholesale the first time it is wrong at 2am, and then there is no guard at all.
`HSTACK_DB_WRITE_GUARD_OVERRIDE=1` is the whole hatch: a single name, so it is
greppable; refusal is still LOGGED when it is used, so the override leaves a
trace; and it is per-process rather than a file, so it cannot be left on by
accident the way a config key can.

WHAT A REFUSAL MUST SAY
-----------------------
The dataset, the host that holds it, when that host last synced, and the exact
command that would fix it. A refusal an operator cannot act on is an outage they
report to themselves; naming the fix is the difference between a guard and an
obstacle.

Consumers call `require_writable` and let it raise. The wiring in each app is a
few lines; everything that decides anything is here, per the fleet's rule that
shared logic lives upstream and consumers only call it.
"""

from __future__ import annotations

import os
import sys
import time as _time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from db_lease_predicates import is_expired  # noqa: E402
from db_lease_refusal import QUIET, LeaseRefused, remedy_command  # noqa: E402
from db_lease_shape import read_lease  # noqa: E402
from db_lease_state import (  # noqa: E402
    Lease,
    lease_path,
)

OVERRIDE_ENV = "HSTACK_DB_WRITE_GUARD_OVERRIDE"
# Its own exit code so a caller can tell "you may not write" from a crash. The
# apps map it onto their own refusal; the number is what a shell script reads.
EXIT_NOT_WRITER = 11


class NotTheWriter(Exception):
    """Refusal, carrying everything an operator needs to act on it."""

    def __init__(self, message: str, *, dataset: str) -> None:
        super().__init__(message)
        self.message = message
        self.dataset = dataset


@dataclass(frozen=True)
class Verdict:
    """The answer, and the sentence that goes with it."""

    writable: bool
    reason: str
    overridden: bool = False


def _host_id_or_none(env: dict[str, str]) -> str | None:
    """This host's declared id, or None — never a guess.

    `db_lease_state.read_host_id` EXITS when the id is missing, which is right
    for a CLI and wrong here: this runs inside an application, and a guard that
    kills the process it is protecting has answered a different question. An
    absent id is simply "not the writer", because a host that cannot say who it
    is cannot be the holder of anything.
    """
    raw = env.get("HSTACK_HOST_ID_FILE", "~/.hstack/host-id")
    try:
        text = Path(raw).expanduser().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def read_lease_without_exiting(dataset: str, source: dict[str, str]) -> tuple[Lease | None, str | None]:
    """The lease, or the lease reader's refusal as text — never a process exit.

    `db_lease_shape.read_lease` EXITS on a lease it cannot trust (unreadable,
    malformed, a holder cleared without its token). That is right for the CLI and
    the same wrong answer here as `read_host_id`: the app would die instead of
    starting read-only. The reader's one-sentence reason comes back as the value,
    carried in the verdict rather than lost with the exit.
    """
    # PUBLIC because the sync agent and `--reseed` read leases too, and each read
    # through the exiting CLI reader aborted a whole tick on one bad lease (round 2
    # of hstack#1774). One non-exiting reader, three callers.
    #
    # TAKEN AS A VALUE, PER THREAD: `redirect_stderr` swapped the process-wide
    # stream, so two request threads could leave `sys.stderr` pointing at a
    # dead buffer (round 8). The reader's refusal carries its own sentence.
    was_quiet = getattr(QUIET, "on", False)
    QUIET.on = True
    try:
        return read_lease(lease_path(dataset, source)), None
    except LeaseRefused as refusal:
        return None, refusal.message
    finally:
        QUIET.on = was_quiet


def _last_sync(lease: Lease) -> str:
    stamp = lease.get("last_heartbeat")
    if not isinstance(stamp, (int, float)):
        return "never (no heartbeat recorded)"
    when = datetime.fromtimestamp(float(stamp), tz=UTC)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _handoff_command(dataset: str, holder: str, this_host: str | None) -> str:
    """The exact command that fixes it — which means one that actually runs.

    This produced `handoff --dataset X --to < this host>`, wrong twice:
    `db-lease.py handoff` takes the dataset POSITIONALLY, and the angle brackets
    are a shell redirection, so pasting the remedy truncated a file instead of
    handing over the lease. A refusal that promises the fixing command must mean
    it, so the host is substituted and the syntax is the parser's.
    """
    target = this_host or "$(cat ~/.hstack/host-id)"
    return f"{remedy_command('handoff', dataset, to=target)}  # run this on {holder}"


def _refuse_unknown(
    dataset: str, source: dict[str, str], host: str | None, lease: Lease | None, untrusted: str | None
) -> Verdict | None:
    """Refusals where the guard cannot even tell who should be writing.

    UNKNOWN IS NOT PERMISSION. Each branch here is a question the guard could not
    answer — no host id, no readable lease, a lease naming nobody — and every one
    of them fails closed, because the alternative is a host writing on the
    strength of a question it never resolved.
    """
    if host is None:
        return Verdict(
            False,
            f"this host does not declare an id (no readable "
            f"{source.get('HSTACK_HOST_ID_FILE', '~/.hstack/host-id')}), so it cannot be the "
            f"holder of {dataset!r}. Write it with the id this machine is configured as.",
        )
    if untrusted is not None:
        return Verdict(
            False,
            f"the lease for {dataset!r} cannot be trusted, so it says nothing about who may write "
            f"here, and unknown is not permission — {untrusted}",
        )
    if lease is None:
        return Verdict(
            False,
            f"no lease is readable for {dataset!r} on this host, so whether it may be written "
            f"here is unknown — and unknown is not permission. Take the lease deliberately, or "
            f"sync from the host that holds it.",
        )
    return _refuse_holderless(dataset, lease)


def _refuse_holderless(dataset: str, lease: Lease) -> Verdict | None:
    """The refusal for a readable lease that names nobody; None when it names a holder.

    Split from `_refuse_unknown` at the 30-line cap: the branches there are about
    what could not be READ, this one about what the lease that WAS read says.
    """
    holder = lease.get("holder")
    if not isinstance(holder, str) or not holder:
        # There is no `active` field in this lease model — an earlier version of
        # this guard required one, and so refused every legitimate holder
        # (round 1 of hstack#1774). A lease HOLDS or it does not, and that is the
        # `holder` field.
        return Verdict(
            False,
            f"the lease file for {dataset!r} names no holder, so it says nothing about who may "
            f"write. Take the lease deliberately before writing.",
        )
    return None


def _refuse_not_writer(dataset: str, host: str, lease: Lease, now: float | None) -> Verdict | None:
    """Refusals where the holder is known and it is not this host, or not now."""
    holder = lease.get("holder")
    if holder != host:
        return Verdict(
            False,
            f"{dataset!r} is held by {holder!r}, not by this host ({host}). It last synced at "
            f"{_last_sync(lease)}. To move it here, run:\n    "
            f"{_handoff_command(dataset, str(holder), host)}",
        )
    # NOT optional. This read `now is not None`, and the CLI calls `evaluate`
    # without a clock — so a holder whose lease had expired got a WRITABLE
    # verdict from the one entry point an operator actually runs (round 1 of
    # hstack#1774). The parameter stays for injection; its default is the real
    # clock, because a guard that skips a check when nobody passes an argument
    # is a guard that is off by default.
    if is_expired(lease, now if now is not None else _time.time()):
        # Expired is NOT free — the same rule the lease itself enforces. A host
        # whose own lease has expired has been out of contact, and resuming
        # writes on that basis is precisely how two primaries appear.
        return Verdict(
            False,
            f"this host holds {dataset!r} but its lease has EXPIRED, which does not make it "
            f"free: the peer may have taken it while this host was away. Renew it, or take it "
            f"by force deliberately.",
        )
    return None


def evaluate(
    dataset: str,
    *,
    env: dict[str, str] | None = None,
    now: float | None = None,
) -> Verdict:
    """The whole decision, as a value, so every path is testable.

    Returns rather than raises, because the two consumers want different things
    from the same answer: a CLI refuses a command, a server starts read-only and
    says so in its UI. A helper that could only raise would force one of them to catch
    an exception to implement its normal behaviour.

    The refusals are split in two so that the override is applied in exactly ONE
    place: every branch used to call `_with_override` itself, which is five
    chances to forget it and no way for a reader to see that they all agree.
    """
    source = dict(os.environ) if env is None else env
    override = source.get(OVERRIDE_ENV, "").strip()
    host = _host_id_or_none(source)

    # READ ONCE, and the same record answers every question. A second read here
    # could fail (a lease mid-rewrite, or deleted) and was taken as "no refusal":
    # a WRITABLE verdict that skipped the holder and expiry checks (round 4 of
    # hstack#1774). There is no second read to race.
    lease, untrusted = read_lease_without_exiting(dataset, source)
    refusal = _refuse_unknown(dataset, source, host, lease, untrusted)
    if refusal is None:
        if host is None or lease is None:
            # `_refuse_unknown` refuses both; if that ever changes, CLOSED.
            refusal = Verdict(False, f"the guard could not establish who may write {dataset!r}.")
        else:
            refusal = _refuse_not_writer(dataset, host, lease, now)
    if refusal is not None:
        return _with_override(refusal, override)
    return Verdict(True, f"this host ({host}) holds the lease for {dataset!r}")


def _with_override(verdict: Verdict, override: str) -> Verdict:
    """The one escape hatch, and it never hides that it was used.

    An override that produced a silent success would make the guard untestable
    from the outside and unauditable afterwards. The reason travels with the
    verdict so every consumer's own log and UI carry it without agreeing on a
    format first.
    """
    if override not in {"1", "true", "yes"}:
        return verdict
    return Verdict(
        True,
        f"OVERRIDDEN by {OVERRIDE_ENV}={override}: the guard would have refused, and the "
        f"reason was — {verdict.reason}",
        overridden=True,
    )


def require_writable(
    dataset: str, *, env: dict[str, str] | None = None, now: float | None = None
) -> Verdict:
    """`evaluate`, but raising. For callers that only have one thing to do."""
    verdict = evaluate(dataset, env=env, now=now)
    if not verdict.writable:
        raise NotTheWriter(verdict.reason, dataset=dataset)
    return verdict


def main(argv: list[str] | None = None) -> int:
    """A CLI, so a shell script and a Makefile can ask the same question."""
    import argparse  # noqa: PLC0415 — only the CLI needs it.

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dataset")
    args = parser.parse_args(argv)
    verdict = evaluate(args.dataset)
    # A REFUSAL IS A DIAGNOSTIC, so it goes to stderr. stdout is what a caller
    # captures as the answer, and a `$(...)` capture would otherwise swallow the
    # one sentence explaining why the write is not allowed.
    print(verdict.reason, file=sys.stdout if verdict.writable else sys.stderr)
    return 0 if verdict.writable else EXIT_NOT_WRITER


if __name__ == "__main__":
    raise SystemExit(main())
