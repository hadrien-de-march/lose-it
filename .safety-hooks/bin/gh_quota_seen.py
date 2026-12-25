#!/usr/bin/env python3
"""The REST core quota GitHub really reported on a response, beside the ``rate_limit`` reading (2026-12-19).

On 2026-12-19 at 07:47 Paris, real reads by one user answered HTTP 403 with ``X-RateLimit-Resource: core``,
``X-RateLimit-Used: 5000``, ``X-RateLimit-Remaining: 0`` and a reset at 07:59:43, while ``gh api rate_limit`` in the
same minute said core used 265, remaining 4735, reset 08:39:44. The free endpoint misreported the bucket, so the quota
floor, which judged from it alone, kept sending reads into an empty bucket.

So every cached GET (gh_etag_cache.py) records its response's ``X-RateLimit-Remaining`` and ``X-RateLimit-Reset`` for
the core resource here, one small file per credential and host beside the floor's own reading, and the floor judges
with the LOWER of the two. A real reading counts only while it is fresh: seen under ``SEEN_FRESH_SECONDS`` ago and its
reset still ahead. So a stale low reading never blocks, and a real 0 blocks until it ages out or its reset passes; the
next read then sees the bucket again. The file holds three numbers, never a token, URL or body.

The floor's own reading is shared by every caller of one credential (``SharedReading``). Until 2026-12-23 the caller
that refreshed it held the lock during the whole ``rate_limit`` request, so with 30 calls alive on a loaded host each
one queued behind that request, again and again: 25 to 43 s for a read ``gh`` answers in 3.4 s. Now the lock covers
only the read and the write of the file. One caller at a time refreshes, under a second lock (``<digest>.refresh``);
the others go on with the last reading less every call counted since, but only while that reading is under
``LAST_SECONDS`` old and stands ``LAST_MARGIN`` of the limit above their floor. Nearer to the floor they wait.

An answer that a paginated read outdated during the request admits a call under that same margin only. Nearer to the
floor the refresher asks again, ``EXPIRED_PROBES`` times in all, then refuses.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from collections.abc import Mapping
from pathlib import Path

TYPE_CHECKING = False  # typing's own name for it costs an import on every gh call
if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

    #: Whether the reading is above the caller's floor, the reading judged, and the note ``lowest`` adds.
    Verdict = tuple[bool, dict[str, float], str]

#: How long a response's real reading counts; older, it is ignored and ``rate_limit`` alone decides.
SEEN_FRESH_SECONDS = 60.0
_FIELDS = ("remaining", "reset", "seen_at")
#: How old the last reading may be for a caller that goes on with it while another caller refreshes it.
LAST_SECONDS = 120.0
#: How far above the caller's floor that reading must stand, as a fraction of the limit: the room for the pages of
#: running multi-request reads, which nobody has counted yet.
LAST_MARGIN = 0.10
#: How many answers in a row may be out of date on arrival before a call near its floor is refused.
EXPIRED_PROBES = 3


def reading_digest(identity: str, host: str) -> str:
    """The name the floor gives one credential's reading on one host; the real reading sits beside it."""
    import hashlib

    return hashlib.sha256(f"{identity}|host:{host}".encode()).hexdigest()[:16]


def token_identity(token: str) -> str:
    """The credential digest gh_quota_argv.credential_identity gives a token gh selects."""
    import hashlib

    return hashlib.sha256(("token:" + token).encode()).hexdigest()


def load_reading(handle: TextIO) -> dict[str, float]:
    """Read locked quota state, naming damaged JSON before the floor refreshes it."""
    handle.seek(0)
    try:
        data = json.loads(handle.read() or "{}")
    except json.JSONDecodeError as exc:
        print(f"hstack/gh: quota reading at {handle.name} has invalid JSON ({exc}); refreshing", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def store_reading(handle: TextIO, data: Mapping[str, float]) -> None:
    """Replace the locked quota state; the inode other callers wait on stays."""
    handle.seek(0)
    handle.truncate()
    handle.write(json.dumps(data))
    handle.flush()


def invalidate_readings(paths: Mapping[str, Path]) -> None:
    """Expire completed reads without unlinking the inode other callers may already have locked.

    The balance stays, dated by ``taken_at``, for the callers that go on while one of them refreshes it; ``expiries``
    tells a refresh already under way that its answer may predate the requests of this read."""
    for host, path in paths.items():
        try:
            with open(path, "a+", encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                data = load_reading(handle)
                store_reading(handle, {**data, "read_at": 0, "taken_at": _taken_at(data),
                                       "expiries": data.get("expiries", 0) + 1})
        except OSError as exc:
            print(f"hstack/gh: quota cache invalidation failed for {host or 'the default host'} "
                  f"at {path} ({exc}); its cached balance may be stale until refresh", file=sys.stderr)


def seen_path(reading: Path) -> Path:
    """``<digest>.seen.json`` beside the floor's ``<digest>.json``."""
    return reading.with_name(reading.stem + ".seen.json")


def header_reading(headers: Mapping[bytes, bytes]) -> dict[str, int] | None:
    """``{remaining, reset}`` of a core-resource response's headers, else ``None`` (another resource, or absent)."""
    resource = headers.get(b"x-ratelimit-resource", b"core").strip().lower()
    remaining = headers.get(b"x-ratelimit-remaining", b"").strip()
    reset = headers.get(b"x-ratelimit-reset", b"").strip()
    if resource != b"core" or not remaining.isdigit() or not reset.isdigit():
        return None
    return {"remaining": int(remaining), "reset": int(reset)}


def record(path: Path, headers: Mapping[bytes, bytes], now: float) -> None:
    """Replace the real reading at ``path`` with this response's; a failure is said and never breaks the call."""
    reading = header_reading(headers)
    if reading is None:
        return
    import tempfile

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".seen-", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps({**reading, "seen_at": now}))
        os.replace(temporary, path)
    except OSError as exc:
        print(f"hstack/gh: could not record the response quota reading at {path} ({exc}); the floor judges "
              "from rate_limit alone", file=sys.stderr)


def fresh(path: Path, now: float, max_age: float = SEEN_FRESH_SECONDS) -> dict[str, float] | None:
    """The real reading at ``path`` while fresh (under ``max_age`` old, reset ahead), else ``None``."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        print(f"hstack/gh: unreadable response quota reading at {path} ({exc}); ignored", file=sys.stderr)
        return None
    if not isinstance(data, dict) or not all(type(data.get(k)) in (int, float) for k in _FIELDS):
        return None
    if not 0 <= now - float(data["seen_at"]) < max_age or float(data["reset"]) <= now:
        return None
    return {key: float(data[key]) for key in _FIELDS}


def lowest(data: Mapping[str, float], reading: Path, now: float) -> tuple[dict[str, float], str]:
    """``data`` lowered to the fresh real reading beside ``reading`` when that is lower, and a note saying so."""
    seen = fresh(seen_path(reading), now)
    if seen is None or seen["remaining"] >= data["remaining"]:
        return dict(data), ""
    note = (f"\nhstack/gh: GitHub's own response headers said {int(seen['remaining'])} core calls left "
            f"{int(now - seen['seen_at'])} s ago while rate_limit said {int(data['remaining'])}; the floor "
            "judged the lower.")
    return {**data, "remaining": seen["remaining"], "reset": seen["reset"]}, note


def _taken_at(data: Mapping[str, float]) -> float:
    """When ``rate_limit`` gave this balance; ``read_at`` says the same until the reading is expired."""
    return float(data.get("taken_at", data.get("read_at", 0)))


class SharedReading:
    """One caller's judgement of the shared reading at ``path``: its floor is ``fraction`` of the limit, and an
    admitted call takes ``spend`` off the balance.

    Beside ``remaining``, ``limit`` and ``reset`` the file holds ``read_at`` (0 once expired), ``taken_at``, and four
    counters: ``spent`` (calls taken off), ``expiries``, ``probes`` (finished refreshes) and ``failed`` (the last one
    gave no reading). Two callers compare the counters, never their clocks."""

    def __init__(self, path: Path, now: float, fraction: float, spend: int) -> None:
        self.path, self.fraction, self.spend = path, fraction, spend
        self._entered, self._clock = now, time.monotonic()

    @property
    def now(self) -> float:
        """The caller's clock, moving on while it waits: a reading dated by the entry time of a caller that had
        waited 30 s was stale when it was stored, so the next caller asked again (2026-12-23)."""
        return self._entered + time.monotonic() - self._clock

    def judge(self, probe: Callable[[], Mapping[str, float] | None], max_age: float,
              ample_age: float = 0.0) -> Verdict | None:
        """The verdict on a reading under ``max_age`` old, or under ``ample_age`` while far above the floor, asking
        ``probe`` for one if need be; ``None`` when the quota could not be read, by this caller or by the one it
        waited for."""
        def current(data: Mapping[str, float]) -> bool:
            age = self.now - float(data.get("read_at", 0))
            return self.now < float(data.get("reset", 0)) and (
                age < max_age or (age < ample_age and self._ample(data)))

        self.path.parent.mkdir(parents=True, exist_ok=True)
        before, verdict = self._take(current)
        if verdict is not None:
            return verdict
        with open(self.path.with_suffix(".refresh"), "a", encoding="utf-8") as turn:
            try:
                fcntl.flock(turn, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                _, verdict = self._take(self._ample)
                if verdict is not None:
                    return verdict
                fcntl.flock(turn, fcntl.LOCK_EX)
            latest, verdict = self._take(lambda data: current(data) or self._refreshed(data, before))
            if verdict is not None:
                return verdict
            if latest.get("failed") and latest.get("probes", 0) != before.get("probes", 0):
                return None  # a second probe would only make the next waiter wait as long again
            return self._refresh(probe, latest)

    def _refresh(self, probe: Callable[[], Mapping[str, float] | None], asked: Mapping[str, float]) -> Verdict | None:
        """The verdict on what ``probe`` answers, asked again while the answer proves nothing (``_unproven``)."""
        for _ in range(EXPIRED_PROBES):
            asked, verdict = self._settle(probe(), asked)
            if verdict is not None or asked.get("failed"):
                return verdict
        judged, note = lowest(asked, self.path, self.now)  # the balance that was found too near the floor
        return False, judged, (f"{note}\nhstack/gh: {EXPIRED_PROBES} rate_limit answers in a row were out of date on "
                               "arrival: reads of many requests ended meanwhile, and their last requests may "
                               "be missing from this balance.")

    def _ample(self, data: Mapping[str, float]) -> bool:
        """Whether the last reading is recent enough, and far enough above the floor, to go on with it."""
        if not self.now - _taken_at(data) < LAST_SECONDS or not self.now < float(data.get("reset", 0)):
            return False
        return lowest(data, self.path, self.now)[0]["remaining"] > data["limit"] * (self.fraction + LAST_MARGIN)

    def _above(self, judged: Mapping[str, float]) -> bool:
        return judged["remaining"] > int(judged["limit"] * self.fraction)

    def _unproven(self, expired: Mapping[str, float]) -> bool:
        """Whether an answer that a read of many requests expired may no longer be above the floor it shows.

        That read's last requests may be missing from it, and nobody knows their number: only ``LAST_MARGIN`` covers
        them. An answer at the floor already is a refusal whatever they were. A read that is running (it spends
        nothing here) is judged on the answer it got: its next poll asks again."""
        return (self.spend > 0 and self._above(lowest(expired, self.path, self.now)[0])
                and not self._ample(expired))

    def _refreshed(self, data: Mapping[str, float], before: Mapping[str, float]) -> bool:
        """Whether the probe this caller waited for answered, with nothing expiring its answer since."""
        return (data.get("probes", 0) != before.get("probes", 0) and not data.get("failed")
                and float(data.get("read_at", 0)) > 0 and self.now < float(data.get("reset", 0)))

    def _take(self, usable: Callable[[Mapping[str, float]], bool]) -> tuple[dict[str, float], Verdict | None]:
        """The stored reading, and the verdict on it when it is ``usable``: read, judged and spent under one lock."""
        with open(self.path, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            data = load_reading(handle)
            if usable(data):
                return data, self._judged(handle, data)
            if not data:
                store_reading(handle, {})  # a damaged file is named once, not at every step
            return data, None

    def _settle(self, core: Mapping[str, float] | None,
                asked: Mapping[str, float]) -> tuple[dict[str, float], Verdict | None]:
        """Store what the probe answered, less the calls counted since it was ``asked``, then judge it: no verdict
        when the probe failed (``failed`` is set) or when its answer is ``_unproven``."""
        with open(self.path, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            data = load_reading(handle)
            probes = data.get("probes", 0) + 1
            if core is None:
                data = {**data, "probes": probes, "failed": 1}
                store_reading(handle, data)
                return data, None
            spent, expiries = data.get("spent", 0), data.get("expiries", 0)
            counted = max(0, spent - asked.get("spent", 0))  # GitHub may have them already: the lower count is safe
            expired, now = expiries != asked.get("expiries", 0), self.now
            data = {
                **core, "remaining": max(0, core["remaining"] - counted), "read_at": 0 if expired else now,
                "taken_at": now, "spent": spent, "expiries": expiries, "probes": probes, "failed": 0}
            if expired and self._unproven(data):
                store_reading(handle, data)
                return data, None
            return data, self._judged(handle, data)

    def _judged(self, handle: TextIO, data: dict[str, float]) -> Verdict:
        """Judge ``data`` (rate_limit can under-report a spent bucket, 2026-12-19) and store the balance it leaves,
        so the next caller of this shared reading starts one call lower."""
        judged, note = lowest(data, self.path, self.now)
        above = self._above(judged)
        if above:
            data = {**judged, "remaining": judged["remaining"] - self.spend,
                    "spent": data.get("spent", 0) + self.spend}
        store_reading(handle, data)
        return above, judged, note
