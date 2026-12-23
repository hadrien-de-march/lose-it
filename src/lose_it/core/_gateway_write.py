"""Send once, then read back: the rules every diary write through the gateway follows.

Shared by the food (:mod:`lose_it.core.food_log_write`) and exercise
(:mod:`lose_it.core.exercise_log_write`) writers:

1. one transaction, sent once: the server must echo its id (its own
   acknowledgement), or the call raises;
2. a fresh change-feed read must carry every entry as sent, or the call raises;
   a read that fails after the acknowledgement raises the writer's own error
   too (:func:`read_after_ack`), never a bare transport error.

Nothing here ever resends: an unacknowledged or unconfirmed write may still
have landed, so the caller reads the day before deciding anything.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence

from .._logging import logger
from ._http import HttpClient
from .gateway import (
    EntityValue,
    GatewayError,
    GatewayResponse,
    _user_id,
    current_sync_token,
    encode_bundle,
    encode_transaction,
    fetch_changes,
    next_transaction_id,
)

#: How far before the send the read-back starts reading the feed.
FEED_MARGIN_MS = 60_000


def now_ms() -> int:
    return int(time.time() * 1000)


def send_once(
    http: HttpClient,
    *,
    ids: str,
    rows: list[EntityValue],
    error: type[GatewayError],
    food_log_entries: tuple[bytes, ...] = (),
    exercise_log_entries: tuple[bytes, ...] = (),
    active_foods: tuple[bytes, ...] = (),
    food_servings: tuple[bytes, ...] = (),
) -> tuple[int, int]:
    """Send one transaction; return its id and when it left. Raises ``error`` if not acknowledged.

    ``ids`` names the entries in every error message. ``active_foods`` and
    ``food_servings`` are the rows of a food new to the account, sent in the
    same transaction as its entry.
    """
    token = current_sync_token(http)
    transaction_id = next_transaction_id()
    transaction = encode_transaction(
        transaction_id,
        rows,
        food_log_entries=food_log_entries,
        exercise_log_entries=exercise_log_entries,
        active_foods=active_foods,
        food_servings=food_servings,
    )
    body = encode_bundle([transaction], sync_token=token, database_user_id=_user_id(http))
    started = now_ms()
    try:
        response = GatewayResponse.decode(http.post_gateway(body))
    except Exception as exc:
        raise error(
            f"transaction {transaction_id} for entries {ids} got no usable answer ({exc}); it may "
            "still have landed: read the day before writing again (never resend blindly)"
        ) from exc
    logger.info(
        "gateway write: tx={tx} food={food} exercise={exercise} new_foods={new}",
        tx=transaction_id,
        new=len(active_foods),
        food=len(food_log_entries),
        exercise=len(exercise_log_entries),
    )
    if transaction_id not in response.acked_transaction_ids:
        raise error(
            f"transaction {transaction_id} for entries {ids} was not acknowledged; it may still "
            "have landed: read the day before writing again (never resend blindly)"
        )
    return transaction_id, started


def read_after_ack[T](read: Callable[[], T], *, ids: str, error: type[GatewayError]) -> T:
    """Run ``read``, a change-feed read made after the server acknowledged a write.

    The write has landed, so any failure of the read (a timeout, an
    undecodable answer) is raised as the writer's own ``error`` naming the
    entries, with the cause kept: the caller can tell an acknowledged write
    from one that never left, and reconcile it.
    """
    try:
        return read()
    except Exception as exc:
        raise error(
            f"acknowledged, but the change-feed read-back for entries {ids} failed ({exc}); "
            "read the day before writing again (never resend blindly)"
        ) from exc


def latest_in_feed[E](
    http: HttpClient,
    since_ms: int,
    decode: Callable[[bytes], list[E]],
    key: Callable[[E], bytes],
    updated: Callable[[E], int],
) -> dict[bytes, E]:
    """The latest copy of every entry ``decode`` finds in the change feed since ``since_ms``."""
    latest: dict[bytes, E] = {}
    for transaction in fetch_changes(http, since_ms).transactions:
        for entry in decode(transaction):
            seen = latest.get(key(entry))
            if seen is None or updated(entry) >= updated(seen):
                latest[key(entry)] = entry
    return latest


def read_back[E](
    http: HttpClient,
    sent: Sequence[E],
    since_ms: int,
    *,
    decode: Callable[[bytes], list[E]],
    key: Callable[[E], bytes],
    updated: Callable[[E], int],
    matches: Callable[[E, E], bool],
    error: type[GatewayError],
    attempts: int,
    pause_s: float,
) -> list[E]:
    """Poll the change feed (read-only) until every sent entry is stored as sent."""
    ids = ", ".join(key(e).hex() for e in sent)
    stored: dict[bytes, E] = {}
    for attempt in range(attempts):
        if attempt:
            time.sleep(pause_s)
        feed = read_after_ack(
            lambda: latest_in_feed(http, since_ms - FEED_MARGIN_MS, decode, key, updated),
            ids=ids,
            error=error,
        )
        stored = {key(e): feed[key(e)] for e in sent if key(e) in feed}
        if all(key(e) in stored and matches(e, stored[key(e)]) for e in sent):
            return [stored[key(e)] for e in sent]
    raise error(_not_as_sent(sent, stored, key, matches))


def _not_as_sent[E](
    sent: Sequence[E],
    stored: dict[bytes, E],
    key: Callable[[E], bytes],
    matches: Callable[[E, E], bool],
) -> str:
    """Why the last read-back failed: the entries it lacked, and those stored differently."""
    missing = [key(e).hex() for e in sent if key(e) not in stored]
    differ = [key(e).hex() for e in sent if key(e) in stored and not matches(e, stored[key(e)])]
    return (
        f"acknowledged, but the change feed does not carry the entries as sent: missing {missing}, "
        f"different {differ}; read the day before writing again (never resend blindly)"
    )
