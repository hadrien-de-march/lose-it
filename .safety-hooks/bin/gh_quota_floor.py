#!/usr/bin/env python3
"""The shared GitHub REST quota floor every ``gh`` read passes through (hstack#3982).

One account's REST core bucket (5000/h for a user token) is shared by every session, daemon and launchd job that runs
``gh`` as that account. On 2026-11-06 it ran dry three times in one morning: background pollers alone spent about
2,400 calls an hour, and one bulk reader (a deploy-evidence check reading 72 h of runs, a 432-job shard-wall read)
spent the rest. While it is empty, everyone fails together: the scalers create no capacity and the merge gate cannot
read.

The ``gh`` safety wrapper hands every candidate call to ``run``. A REST read is refused, loudly and before it is sent,
once the bucket's remaining calls fall under its caller's class floor, a fraction of the token's own limit so a CI job
token (1000/h) gets proportionate floors:

* ``bulk`` (one-shot readers: deploy evidence, shard walls, check-platform,
  platform-cost, the dashboard) stops at 30 % remaining;
* ``default`` (pollers, sessions, anything that declares nothing) at 10 %;
* ``critical`` (the merge gate, the merge janitor, the CI scalers, and PRODUCTION DEPLOY calls: a deploy
  preflight, a production roll or rollback) is never refused.

A caller declares its class in ``HSTACK_GH_CLASS``. Writes always pass, as do GraphQL (its own bucket) and
``rate_limit`` (free). The reading comes from the free ``rate_limit`` endpoint and is shared for 20 s, per credential
gh selects for the host (asked of ``gh auth token``, a local read), through a locked file, each admitted read counting
one call against it, so a fast bulk reader meets its floor between two readings instead of overshooting by a burst.
Each host has its own bucket, and a read is judged on every host it can reach.

One invocation is not one request: ``gh api --paginate`` sends one per page and ``gh run watch`` polls until the run
ends. So an admitted read runs as this helper's child, and the reading is taken again every ``POLL_SECONDS`` while it
runs; once it is at the floor the child is stopped and the command exits 75. The overshoot is bounded by what ``gh``
sends in one poll interval. Completion invalidates every affected reading under its lock: a fast paginated read can
spend many requests before the first poll, so admission must refresh it.

A refusal exits 75 and names the class, the floor, the remaining calls and the reset; otherwise the exit code is
``gh``'s own. The helper never stands between a caller and GitHub on its own failure: an unreadable quota or an
internal error admits the call and says so on stderr.

Eligible plain GETs also use gh_etag_cache.py to revalidate shared response bodies, and inside its poll floor
(hstack#4872) are answered from it with no request. Every call it sees, judged or not and of every class, is also
appended to the per-call ledger beside the readings (``gh_quota_ledger.py``, hstack#4183), so ``gh_quota_ledger.py
report`` can say who spends the bucket."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TextIO

#: The fraction of the token's limit each class keeps in reserve.
FLOOR_FRACTIONS = {"bulk": 0.30, "default": 0.10, "critical": 0.0}
#: How long one ``rate_limit`` reading is shared before the next caller reads again.
FRESH_SECONDS = 20.0
#: How often a running read is checked again (``HSTACK_GH_QUOTA_POLL_SECONDS`` overrides it).
POLL_SECONDS = 3.0
EXIT_REFUSED = 75
# The argv half lives beside this file (the 400-line cap). Should it be missing, main() passes every call through.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from gh_quota_argv import REST_WRITE_VERBS as REST_WRITE_VERBS  # noqa: E402 - re-exported for the tests
    from gh_quota_argv import credential_identity, destination_hosts, is_core_read, load_reading, refusal  # noqa: E402
    from gh_quota_seen import lowest, reading_digest  # noqa: E402 - the real response headers (2026-12-19)
except ImportError as _missing:
    ARGV_HELPER_ERROR: ImportError | None = _missing
else:
    ARGV_HELPER_ERROR = None
# The per-call ledger (hstack#4183) is optional: without it every call still runs, and says it went unrecorded.
try:
    from gh_quota_ledger import record as record_call  # noqa: E402
except ImportError as _no_ledger:
    LEDGER_ERROR: ImportError | None = _no_ledger
else:
    LEDGER_ERROR = None

# A partially synced installation can lack the cache; quota admission still works.
ETAG_ERROR: ImportError | None = None
try:
    from gh_etag_cache import CachedRequest, StreamingOutput, prepare  # noqa: E402
    from gh_etag_store import CacheEvents, failure_cause  # noqa: E402
except ImportError as _no_cache:
    ETAG_ERROR = _no_cache


def caller_class(env: Mapping[str, str]) -> str:
    """The caller's declared class; an unknown name is the default, said once on stderr."""
    klass = env.get("HSTACK_GH_CLASS", "").strip().lower() or "default"
    if klass not in FLOOR_FRACTIONS:
        print(f"hstack/gh: HSTACK_GH_CLASS={klass!r} is not one of {sorted(FLOOR_FRACTIONS)}; "
              "using 'default'", file=sys.stderr)
        return "default"
    return klass


def reading_path(env: Mapping[str, str], host: str, identity: str) -> Path:
    """The shared reading for one credential (``credential_identity``) on one host, named by a digest."""
    return quota_root(env) / f"{reading_digest(identity, host)}.json"


def quota_root(env: Mapping[str, str]) -> Path:
    """Where the readings and the call ledger live: ``HSTACK_GH_QUOTA_DIR``, else the user cache dir."""
    home = env.get("XDG_CACHE_HOME") or str(Path(env.get("HOME", "/tmp")) / ".cache")
    return Path(env.get("HSTACK_GH_QUOTA_DIR") or Path(home) / "hstack" / "gh-quota")


def read_core(real_gh: str, env: Mapping[str, str], host: str = "") -> dict[str, int] | None:
    """``{remaining, limit, reset}`` of ``host``'s free ``rate_limit`` endpoint, or ``None`` with the reason said."""
    probe = [real_gh, "api", *(["--hostname", host] if host else []), "rate_limit", "--jq", ".resources.core"]
    try:
        done = subprocess.run(probe, capture_output=True, text=True, timeout=15, env=dict(env), check=False)
        core = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        print(f"hstack/gh: quota floor could not read rate_limit ({exc})", file=sys.stderr)
        return None
    if not isinstance(core, dict) or not all(isinstance(core.get(k), int) for k in ("remaining", "limit", "reset")):
        print(f"hstack/gh: quota floor got no core reading (rc={done.returncode}: {done.stderr.strip()[:200]})",
              file=sys.stderr)
        return None
    return {key: int(core[key]) for key in ("remaining", "limit", "reset")}


def _store(handle: TextIO, data: Mapping[str, float]) -> None:
    handle.seek(0)
    handle.truncate()
    handle.write(json.dumps(data))
    handle.flush()


def unknown_quota(klass: str, host: str, *, mid_run: bool) -> tuple[bool, str]:
    """No reading of ``host``'s quota: a bulk read is refused before it is sent; every other call goes through.

    OPERATOR DECISION 2026-11-07 (hstack#4037/#4038, "Refuse bulk only"): the floor exists to stop bulk readers
    emptying the shared bucket, so an unknown quota refuses them; a default or critical call, and a bulk read
    already running, are never broken by a failed probe.
    """
    if klass == "bulk" and not mid_run:
        return False, (f"hstack/gh: QUOTA UNKNOWN - the REST quota of {host or 'the default host'} could not be "
                       "read, so this bulk read was refused before it was sent (hstack#4037). Retry once "
                       "rate_limit answers; set HSTACK_GH_CLASS=critical only for a merge-gate, CI-capacity or "
                       "PRODUCTION DEPLOY call (deploy preflight, a production roll or rollback).")
    print("hstack/gh: quota floor has no reading; passing this call through", file=sys.stderr)
    return True, ""


def _judge(real_gh: str, env: Mapping[str, str], klass: str, now: float, *,
           host: str, path: Path, max_age: float, spend: int, mid_run: bool) -> tuple[bool, str]:
    """Compare ``host``'s shared reading at ``path``, read again once older than ``max_age``; spend if above."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        data = load_reading(handle)
        if now - float(data.get("read_at", 0)) >= max_age or now >= float(data.get("reset", 0)):
            core = read_core(real_gh, env, host)
            if core is None:
                return unknown_quota(klass, host, mid_run=mid_run)
            data = {**core, "read_at": now}
        floor = int(data["limit"] * FLOOR_FRACTIONS[klass])
        judged, real = lowest(data, path, now)  # rate_limit can under-report a spent bucket (2026-12-19)
        if judged["remaining"] <= floor:
            _store(handle, data)
            return False, refusal(klass, floor, judged, now, mid_run=mid_run, host=host) + real
        _store(handle, {**data, "remaining": data["remaining"] - spend})
    return True, ""


def admit(real_gh: str, argv: Sequence[str], env: Mapping[str, str], now: float,
          klass: str | None = None, cwd: str | None = None) -> tuple[bool, str]:
    """``(True, "")`` to let the call through, ``(False, message)`` to refuse it before it is sent."""
    klass = klass or caller_class(env)
    if not is_core_read(argv) or klass == "critical":
        return True, ""
    for host, path in reading_paths(real_gh, env, destination_hosts(argv, env, cwd)).items():
        above, message = _judge(real_gh, env, klass, now, host=host, path=path, max_age=FRESH_SECONDS, spend=1,
                                mid_run=False)
        if not above:
            return False, message
    return True, ""


def reading_paths(real_gh: str, env: Mapping[str, str], hosts: Sequence[str]) -> dict[str, Path]:
    """Each host's reading, for the credential gh selects there."""
    return {host: reading_path(env, host, credential_identity(real_gh, env, host)) for host in hosts}


def poll_seconds(env: Mapping[str, str]) -> float:
    """``HSTACK_GH_QUOTA_POLL_SECONDS``, else ``POLL_SECONDS``; an unreadable value is named and ignored."""
    raw = env.get("HSTACK_GH_QUOTA_POLL_SECONDS", "").strip()
    try:
        return max(0.05, float(raw)) if raw else POLL_SECONDS
    except ValueError:
        print(f"hstack/gh: HSTACK_GH_QUOTA_POLL_SECONDS={raw!r} is not a number; using {POLL_SECONDS}",
              file=sys.stderr)
        return POLL_SECONDS


def _stop(child: subprocess.Popen[bytes]) -> None:
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def _recheck(real_gh: str, env: Mapping[str, str], klass: str, paths: Mapping[str, Path],
             interval: float) -> tuple[bool, str]:
    """One mid-run check of every host the read can reach; a failed check lets it run, said on stderr."""
    try:
        for host, path in paths.items():
            above, message = _judge(real_gh, env, klass, time.time(), host=host, path=path, max_age=interval,
                                    spend=0, mid_run=True)
            if not above:
                return False, message
    except Exception as exc:  # noqa: BLE001 - a failed re-check must not kill a running read
        print(f"hstack/gh: quota floor re-check failed ({type(exc).__name__}: {exc}); letting it run",
              file=sys.stderr)
    return True, ""


def invalidate_readings(paths: Mapping[str, Path]) -> None:
    """Expire completed reads without unlinking the inode other callers may already have locked."""
    for host, path in paths.items():
        try:
            with open(path, "a+", encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                _store(handle, {})
        except OSError as exc:
            print(f"hstack/gh: quota cache invalidation failed for {host or 'the default host'} "
                  f"at {path} ({exc}); its cached balance may be stale until refresh", file=sys.stderr)


def supervise(real_gh: str, argv: Sequence[str], env: Mapping[str, str], klass: str,
              cwd: str | None = None, cache: CachedRequest | None = None, events: CacheEvents | None = None) -> int:
    """Run an admitted read as a child; stop it with exit 75 once a bucket it can reach is at the floor mid-run."""
    child = subprocess.Popen([real_gh, *(cache.argv if cache else argv)], cwd=cwd,
                             env=cache.env if cache else None,
                             stdout=cache.stdout if cache else None,
                             stderr=subprocess.PIPE if cache or events else None)
    output = StreamingOutput(child, cache, events) if cache or events else child
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda received, _frame: child.send_signal(received))
    interval = poll_seconds(env)
    paths = reading_paths(real_gh, env, destination_hosts(argv, env, cwd)) if klass != "critical" else {}
    try:
        while True:
            try:
                return _wait_child(child, output, interval, cache, events)
            except subprocess.TimeoutExpired:
                pass
            above, message = _recheck(real_gh, env, klass, paths, interval)
            if not above:
                _stop(child)
                if cache:
                    cache.finish(EXIT_REFUSED, *output.communicate(), refused=True)
                elif events:
                    events.write_stderr(output.communicate()[1])
                print(message, file=sys.stderr)
                return EXIT_REFUSED
    finally:
        invalidate_readings(paths)


def _wait_child(child: subprocess.Popen[bytes], output: StreamingOutput | subprocess.Popen[bytes],
                interval: float, cache: CachedRequest | None,
                events: CacheEvents | None = None) -> int:
    if cache or events:
        stdout, stderr = output.communicate(timeout=interval)
        if cache:
            return cache.finish(child.returncode, stdout, stderr)
        if events:
            events.write_stderr(stderr)
    code = child.wait(timeout=interval)
    return code if code >= 0 else 128 - code


def note_call(gh_args: Sequence[str], klass: str, rest_read: bool, refused: bool, cache: str = "bypass",
              cache_cause: str = "", cache_log_error: str = "", remaining: int | None = None, bypass_cause: str = "",
              revalidated_304: bool = False, real_gh: str = "", env: Mapping[str, str] | None = None) -> None:
    """Append the call to the ledger (hstack#4183), its credential read from ``env``, the environment the call was
    sent with (#5791 review); a failed record is said on stderr and never blocks the call."""
    if LEDGER_ERROR is not None:
        print(f"hstack/gh: call ledger unavailable ({LEDGER_ERROR}); this call is not recorded", file=sys.stderr)
        return
    try:
        record_call(gh_args, klass=klass, rest_read=rest_read, refused=refused, root=quota_root(os.environ),
                    env=os.environ if env is None else env, cache=cache, cache_cause=cache_cause,
                    cache_log_error=cache_log_error, remaining=remaining, revalidated_304=revalidated_304,
                    real_gh=real_gh, bypass_cause=bypass_cause)
    except Exception as exc:  # noqa: BLE001 - the ledger must never stand between a caller and GitHub
        print(f"hstack/gh: call ledger write failed ({type(exc).__name__}: {exc}); this call is not recorded",
              file=sys.stderr)


def _prepared(real_gh: str, gh_args: Sequence[str],
              events: CacheEvents | None) -> tuple[CachedRequest | None, CacheEvents | None]:
    if events is None and ETAG_ERROR is None:
        events = CacheEvents(quota_root(os.environ) / "etag-cache")
    try:
        if events is not None:
            return prepare(real_gh, gh_args, os.environ, quota_root(os.environ), events), events
    except Exception as exc:  # noqa: BLE001 - a cache failure must not break gh or leak request text
        if events is not None:
            events.fail("store-error", "load", "", failure_cause(exc), exc)
    return None, events


def _run_admitted(real_gh: str, gh_args: Sequence[str], klass: str, rest_read: bool, judged: bool,
                  events: CacheEvents | None = None, *, settled: bool = False) -> int:
    """A fresh cache entry is served BEFORE quota admission (#4879): a floor hit sends nothing and spends nothing."""
    cache, events = _prepared(real_gh, gh_args, events)
    refused = ""
    try:  # the cleanup covers the floor hit too: a broken stdout still closes the file and records the call
        served = cache.floor_hit(klass, os.environ) if cache is not None else None
        if served is None and not settled:
            judged, refused = _admission(real_gh, gh_args, klass, judged, cache.env if cache else os.environ)
            if refused:
                return _refuse(real_gh, gh_args, klass, rest_read, events, refused, cache.env if cache else None)
        if cache is None:
            _note_cache_call(real_gh, gh_args, klass, rest_read, events)
            if not judged and not (events and events.cause):
                os.execv(real_gh, [real_gh, *gh_args])
            return supervise(real_gh, gh_args, os.environ, klass if judged else "critical",
                             events=events if events and events.cause else None)
        return served if served is not None else supervise(real_gh, gh_args, cache.env,
                                                             klass if judged else "critical", cache=cache)
    finally:
        if cache is not None:
            cache.stdout.close()
            if not refused:
                _note_cache_call(real_gh, gh_args, klass, rest_read, events, env=cache.env)


def _admission(real_gh: str, gh_args: Sequence[str], klass: str, judged: bool,
               env: Mapping[str, str]) -> tuple[bool, str]:
    """``(judged, refusal message)``, the message empty when admitted; the floor's own failure admits the call.

    ``env`` is the environment the read will be sent with (the cache's, which pins the credential it prepared), so
    the quota judged is the quota of the credential that sends it (hstack#5153).
    """
    try:
        allowed, message = admit(real_gh, gh_args, env, time.time(), klass)
    except Exception as exc:  # noqa: BLE001 - the floor must never stand between a caller and GitHub on its own bug
        print(f"hstack/gh: quota floor failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        # A judged bulk read (a REST read, classed bulk) with no admission is the unknown-quota case (hstack#4038).
        allowed, message = unknown_quota(klass if judged else "default", "", mid_run=False)
        judged = False
    return judged, "" if allowed else message


def _refuse(real_gh: str, gh_args: Sequence[str], klass: str, rest_read: bool, events: CacheEvents | None,
            message: str, env: Mapping[str, str] | None = None) -> int:
    note_call(gh_args, klass, rest_read, refused=True, cache=events.outcome if events and events.cause else "bypass",
              cache_cause=events.cause if events else "", cache_log_error=events.log_error if events else "",
              real_gh=real_gh, env=env, bypass_cause=(events.bypass if events else "") or "quota-refused")
    if events is not None:
        events.write_stderr(b"")
    print(message, file=sys.stderr)
    return EXIT_REFUSED


def _uncached(gh_args: Sequence[str], rest_read: bool) -> tuple[str, str]:
    if (ETAG_ERROR is None or not rest_read or gh_args[:1] != ["api"]
            or os.environ.get("HSTACK_GH_ETAG_CACHE", "").strip() == "0"):
        return "bypass", ""
    print(f"hstack/gh-cache: cache helper unavailable ({type(ETAG_ERROR).__name__}: {ETAG_ERROR.name}); "
          "request served without the cache", file=sys.stderr)
    return "unavailable", "import-error"


def _note_cache_call(real_gh: str, gh_args: Sequence[str], klass: str, rest_read: bool,
                     events: CacheEvents | None, *, env: Mapping[str, str] | None = None) -> None:
    outcome, cause = _uncached(gh_args, rest_read) if events is None else (events.outcome, events.cause)
    note_call(gh_args, klass, rest_read, refused=False, cache=outcome, cache_cause=cause, real_gh=real_gh, env=env,
              cache_log_error=events.log_error if events else "", remaining=events.remaining if events else None,
              revalidated_304=events.revalidated_304 if events else False, bypass_cause=events.bypass if events else "")


def main(argv: Sequence[str]) -> int:
    """``gh_quota_floor.py run --gh REAL_GH -- GH_ARGS...``: ``gh``'s own exit code, or 75 for a refusal."""
    if len(argv) < 4 or argv[0] != "run" or argv[1] != "--gh" or argv[3] != "--":
        print("usage: gh_quota_floor.py run --gh REAL_GH -- GH_ARGS...", file=sys.stderr)
        return 2
    real_gh, gh_args, klass, rest_read = argv[2], list(argv[4:]), "default", False
    try:
        if ARGV_HELPER_ERROR is not None:
            raise ARGV_HELPER_ERROR
        klass, rest_read = caller_class(os.environ), is_core_read(gh_args)
    except Exception as exc:  # noqa: BLE001 - the floor must never stand between a caller and GitHub on its own bug
        print(f"hstack/gh: quota floor failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        unknown_quota("default", "", mid_run=False)  # unclassified, so never refused: said on stderr
        return _run_admitted(real_gh, gh_args, klass, rest_read, False, settled=True)
    return _run_admitted(real_gh, gh_args, klass, rest_read, rest_read and klass != "critical")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
