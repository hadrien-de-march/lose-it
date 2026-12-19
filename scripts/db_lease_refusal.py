"""A lease refusal as a VALUE: the exception `db_lease_state.die` raises, and the switch that quiets it.

`die` prints its sentence and exits -- right for the CLI, wrong inside a server,
where the write guard must turn a refusal into a verdict. The guard used to
capture the sentence by swapping the process-wide `sys.stderr`, which is not
thread-safe: two request threads could leave it pointing at a dead buffer and
leak other threads' output into a verdict (review of hstack#1774, round 8).

Here, not in `db_lease_state`, so that file (#1773's) changes by its `die` body and one import.
`LeaseRefused` IS a `SystemExit`, so the CLI's exit code is unchanged; `QUIET`
is per THREAD, so a caller taking refusals as values silences only itself.

`remedy_command` renders the `db-lease.py` command a refusal names as its way
out, for every caller that names one (the write guard and the sync planner).
"""

from __future__ import annotations

import sys
import threading
from typing import NoReturn


class LeaseRefused(SystemExit):
    """A refusal that carries its sentence, so a caller can take it as a value."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(code)
        self.message = message


# `QUIET.on = True` on a thread makes `die` raise without printing, for that thread only.
QUIET = threading.local()


def refuse(message: str, code: int) -> NoReturn:
    """What `db_lease_state.die` does: say why on stderr unless this thread is QUIET, then raise."""
    if not getattr(QUIET, "on", False):
        print(f"db-lease: {message}", file=sys.stderr)
    raise LeaseRefused(message, code)


def remedy_command(verb: str, dataset: str, *, to: str | None = None) -> str:
    """The `db-lease.py` command a refusal names as its remedy: one that RUNS when pasted.

    No `<placeholder>`: angle brackets are shell redirections, so a pasted remedy
    truncated a file instead of running (the guard in round 1, the planner in
    round 10 of hstack#1774). The token is the variable `acquire` printed
    (`DB_LEASE_TOKEN=...`), because a holder path refuses without it.
    """
    target = f" --to {to}" if to is not None else ""
    return f'db-lease.py {verb} {dataset}{target} --token "$DB_LEASE_TOKEN"'
