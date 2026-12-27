#!/usr/bin/env python3
"""The shared GitHub REST quota floor every ``gh`` read passes through (hstack#3982).

One account's REST core bucket (5000/h for a user token) is shared by all that runs ``gh`` as that account. On
2026-11-06 pollers and one bulk reader emptied it three times; while it is empty no scaler or merge gate can read.
The ``gh`` safety wrapper hands every candidate call to ``run``. A REST read is refused, loudly and before it is sent,
once the bucket's remaining calls fall under its caller's class floor, a fraction of the token's own limit so a CI job
token (1000/h) gets proportionate floors:

* ``bulk`` (one-shot readers: shard walls, check-platform, platform-cost, the dashboard) at 30 %;
* ``default`` (pollers, sessions, all that declare nothing but a busy scratch script, gh_quota_scratch.py) at 10 %;
* ``critical`` (merge gate and janitor, CI scalers, PRODUCTION DEPLOY calls: preflight, roll, rollback): never refused.

A caller declares its class in ``HSTACK_GH_CLASS``. Writes always pass, as do GraphQL (its own bucket) and
``rate_limit`` (free). The reading (the free ``rate_limit``) is shared for 20 s per credential and host through a locked
file, each admitted read counting one call, so a bulk reader meets its floor and no burst overshoots it. One caller at
a time refreshes it; far above their floor the others do not wait (``SharedReading``). A read is judged on every host it
can reach. A caller the host's GitHub App names reads as the App; so does a read refused here, if the host allows it.

One invocation is not one request (``--paginate`` sends one per page, ``gh run watch`` polls), so an admitted read
runs as this helper's child and is judged again every ``POLL_SECONDS``, on a reading that old at most near its floor
and ``FRESH_SECONDS`` old far above it; at the floor the child is stopped and the command exits 75. A read that may
have sent several requests (``one_request`` is false) voids every affected reading when it ends. A single request,
counted when admitted, is never judged again: stopping it saves nothing.
A refusal exits 75 and names the class, floor, remaining calls and reset; otherwise the exit code is ``gh``'s own. On
its own failure (an unreadable quota, an internal error) the helper admits the call and says so on stderr.

Eligible plain GETs also go through gh_etag_cache.py (revalidated, or inside its poll floor answered with no request,
hstack#4872); every call it sees, of every class, is appended to the call ledger (gh_quota_ledger.py, hstack#4183)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

#: The fraction of the token's limit each class keeps in reserve.
FLOOR_FRACTIONS = {"bulk": 0.30, "default": 0.10, "critical": 0.0}
#: How long one ``rate_limit`` reading is shared before the next caller reads again.
FRESH_SECONDS = 20.0
#: How often a running read is checked again (``HSTACK_GH_QUOTA_POLL_SECONDS`` overrides it).
POLL_SECONDS = 3.0
EXIT_REFUSED = 75
# The argv half lives beside this file (the 400-line cap). Should it be missing, main() passes every call through.
sys.path.insert(0, str(Path(__file__).resolve().parent))
ARGV_HELPER_ERROR: ImportError | None = None
try:
    from gh_quota_argv import REST_WRITE_VERBS as REST_WRITE_VERBS  # noqa: E402 - re-exported for the tests
    from gh_quota_argv import credential_identity, destination_hosts, is_core_read, one_request, refusal  # noqa: E402
    from gh_quota_credential import adopt_refused, bucket_host, one_call  # noqa: E402
    from gh_quota_seen import SharedReading, invalidate_readings, reading_digest  # noqa: E402
    from gh_quota_seen import load_reading as load_reading  # noqa: E402 - re-exported for the tests
except ImportError as _missing:
    ARGV_HELPER_ERROR = _missing
# A partial sync can lack any helper below: quota admission still works, and stderr names what is missing.
try:
    from gh_quota_scratch import judged_class  # noqa: E402
except ImportError as _no_rule:
    print(f"hstack/gh: the scratch rule is off ({_no_rule}); each call keeps its class", file=sys.stderr)
    judged_class = None
LEDGER_ERROR: ImportError | None = None
try:  # The per-call ledger (hstack#4183).
    from gh_quota_ledger import record as record_call  # noqa: E402
except ImportError as _no_ledger:
    LEDGER_ERROR = _no_ledger
ETAG_ERROR: ImportError | None = None
try:
    from gh_etag_cache import CachedRequest, StreamingOutput, prepare  # noqa: E402
    from gh_etag_store import CacheEvents, failure_cause  # noqa: E402
except ImportError as _no_cache:
    ETAG_ERROR = _no_cache
APP_ERROR: ImportError | None = None
try:  # The App identity (hstack#6943); a partial sync without it keeps every call on the user's token, and says so.
    from gh_app_token import adopt as adopt_app  # noqa: E402
except ImportError as _no_app:
    APP_ERROR = _no_app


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
    """Compare ``host``'s shared reading at ``path``, read again once older than ``max_age`` (far above the floor,
    ``FRESH_SECONDS``); spend if above."""
    fraction = FLOOR_FRACTIONS[klass]
    verdict = SharedReading(path, now, fraction, spend).judge(
        lambda: read_core(real_gh, env, host), max_age, FRESH_SECONDS)
    if verdict is None:
        return unknown_quota(klass, host, mid_run=mid_run)
    above, judged, note = verdict
    if above:
        return True, ""
    floor = int(judged["limit"] * fraction)
    return False, refusal(klass, floor, judged, now, mid_run=mid_run, host=host) + note


def admit(real_gh: str, argv: Sequence[str], env: Mapping[str, str], now: float,
          klass: str | None = None, cwd: str | None = None) -> tuple[bool, str]:
    """``(True, "")`` to let the call through, ``(False, message)`` to refuse it before it is sent."""
    entered, klass = time.monotonic(), klass or caller_class(env)
    if not is_core_read(argv) or klass == "critical":
        return True, ""
    for host, path in reading_paths(real_gh, env, destination_hosts(argv, env, cwd)).items():
        waited = time.monotonic() - entered  # for the credential and for an earlier host's reading
        above, message = _judge(real_gh, env, klass, now + waited, host=host, path=path, max_age=FRESH_SECONDS, spend=1,
                                mid_run=False)
        if not above:
            return False, message
    return True, ""


def reading_paths(real_gh: str, env: Mapping[str, str], hosts: Sequence[str]) -> dict[str, Path]:
    """Each host's reading, for the credential gh selects there."""
    return {host: reading_path(env, bucket_host(host, env), credential_identity(real_gh, env, host)) for host in hosts}


def poll_seconds(env: Mapping[str, str]) -> float:
    """``HSTACK_GH_QUOTA_POLL_SECONDS``, else ``POLL_SECONDS``; an unreadable value is named and ignored."""
    raw = env.get("HSTACK_GH_QUOTA_POLL_SECONDS", "").strip()
    try:
        return max(0.05, float(raw)) if raw else POLL_SECONDS
    except ValueError:
        print(f"hstack/gh: HSTACK_GH_QUOTA_POLL_SECONDS={raw!r} is not a number; using {POLL_SECONDS}", file=sys.stderr)
        return POLL_SECONDS


class MidRunStop(int):
    """The exit status of a read this helper stopped at the floor, told apart from a ``gh`` that itself exited 75."""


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


def supervise(real_gh: str, argv: Sequence[str], env: Mapping[str, str], klass: str,
              cwd: str | None = None, cache: CachedRequest | None = None, events: CacheEvents | None = None) -> int:
    """Run an admitted read as a child; stop one that may send more requests with exit 75 once a bucket it can reach
    is at the floor mid-run."""
    child = subprocess.Popen([real_gh, *(cache.argv if cache else argv)], cwd=cwd,
                             env=getattr(cache, "child_env", cache.env) if cache else None,
                             stdout=cache and cache.stdout, stderr=subprocess.PIPE if cache or events else None)
    output = StreamingOutput(child, cache, events) if cache or events else child
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda received, _frame: child.send_signal(received))
    interval = poll_seconds(env)
    judged_again = klass != "critical" and not one_request(argv)
    paths = reading_paths(real_gh, env, destination_hosts(argv, env, cwd)) if judged_again else {}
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
                print(message + getattr(klass, "why", ""), file=sys.stderr)
                return MidRunStop(EXIT_REFUSED)
    finally:
        invalidate_readings(paths)  # none for a single request: it was counted when admitted


def _wait_child(child: subprocess.Popen[bytes], output: StreamingOutput | subprocess.Popen[bytes],
                interval: float, cache: CachedRequest | None, events: CacheEvents | None = None) -> int:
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
              revalidated_304: bool = False, real_gh: str = "", env: Mapping[str, str] | None = None,
              http_status: int | None = None, stopped: bool = False, requests: int | None = None) -> None:
    """Append the call to the ledger (hstack#4183), its credential read from ``env``, the environment the call was
    sent with (#5791 review); a failed record is said on stderr and never blocks the call."""
    if LEDGER_ERROR is not None:
        print(f"hstack/gh: call ledger unavailable ({LEDGER_ERROR}); this call is not recorded", file=sys.stderr)
        return
    try:
        record_call(gh_args, klass=klass, rest_read=rest_read, refused=refused, root=quota_root(os.environ),
                    env=os.environ if env is None else env, cache=cache, cache_cause=cache_cause,
                    cache_log_error=cache_log_error, remaining=remaining, revalidated_304=revalidated_304,
                    real_gh=real_gh, bypass_cause=bypass_cause, http_status=http_status, stopped_mid_run=stopped,
                    requests=requests)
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
    """A fresh cache entry is served BEFORE quota admission (#4879): a floor hit sends nothing and spends nothing. A
    supervised call is recorded once it ended, so its line can say the floor stopped it; an exec'd one, before."""
    cache, events = _prepared(real_gh, gh_args, events)
    refused, recorded, code = "", False, 0
    try:  # the cleanup covers the floor hit too: a broken stdout still closes the file and records the call
        served = cache.floor_hit(klass, os.environ) if cache is not None else None
        if served is None and not settled:
            judged, refused = _admission(real_gh, gh_args, klass, judged, cache.env if cache else os.environ)
            if refused:
                return _refuse(real_gh, gh_args, klass, rest_read, events, refused, cache.env if cache else None)
        if served is not None:
            return served
        if events is None:
            _warn_uncached(gh_args, rest_read)  # before the call, so gh's own stderr ends the output
        failed = events if cache is None and events and events.cause else None
        if cache is None and not judged and failed is None:
            recorded = True
            _note_cache_call(real_gh, gh_args, klass, rest_read, events)
            os.execv(real_gh, [real_gh, *gh_args])
        code = supervise(real_gh, gh_args, cache.env if cache else os.environ, klass if judged else "critical",
                         cache=cache, events=failed)
        return code
    finally:
        if cache is not None:
            cache.stdout.close()
        if not refused and not recorded:
            _note_cache_call(real_gh, gh_args, klass, rest_read, events, env=cache.env if cache else None,
                             stopped=isinstance(code, MidRunStop))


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
    if APP_ERROR is None and adopt_refused(real_gh, os.environ, gh_args, quota_root(os.environ)):
        return _run_admitted(real_gh, gh_args, klass, rest_read, True)  # judged again, on the App's own bucket
    note_call(gh_args, klass, rest_read, refused=True, cache=events.outcome if events and events.cause else "bypass",
              cache_cause=events.cause if events else "", cache_log_error=events.log_error if events else "",
              real_gh=real_gh, env=env, bypass_cause=(events.bypass if events else "") or "quota-refused")
    if events is not None:
        events.write_stderr(b"")
    print(message + getattr(klass, "why", ""), file=sys.stderr)  # why: gh_quota_scratch.ScratchBulk
    return EXIT_REFUSED


def _uncached(gh_args: Sequence[str], rest_read: bool) -> tuple[str, str]:
    if (ETAG_ERROR is None or not rest_read or gh_args[:1] != ["api"]
            or os.environ.get("HSTACK_GH_ETAG_CACHE", "").strip() == "0"):
        return "bypass", ""
    return "unavailable", "import-error"


def _warn_uncached(gh_args: Sequence[str], rest_read: bool) -> None:
    if ETAG_ERROR is not None and _uncached(gh_args, rest_read)[0] == "unavailable":
        print(f"hstack/gh-cache: cache helper unavailable ({type(ETAG_ERROR).__name__}: {ETAG_ERROR.name}); "
              "request served without the cache", file=sys.stderr)


def _note_cache_call(real_gh: str, gh_args: Sequence[str], klass: str, rest_read: bool,
                     events: CacheEvents | None, *, env: Mapping[str, str] | None = None,
                     stopped: bool = False) -> None:
    outcome, cause = _uncached(gh_args, rest_read) if events is None else (events.outcome, events.cause)
    note_call(gh_args, klass, rest_read, refused=False, cache=outcome, cache_cause=cause, real_gh=real_gh, env=env,
              cache_log_error=events.log_error if events else "", remaining=events.remaining if events else None,
              revalidated_304=events.revalidated_304 if events else False, bypass_cause=events.bypass if events else "",
              http_status=events.http_status if events else None, stopped=stopped,
              requests=events.requests if events else None)


def main(argv: Sequence[str], *, admitted: Callable[..., int] = _run_admitted) -> int:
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
        return admitted(real_gh, gh_args, klass, rest_read, False, settled=True)
    with one_call():
        klass = judged_class(klass, os.environ, quota_root(os.environ)) if rest_read and judged_class else klass
        if rest_read and APP_ERROR is None:
            adopt_app(os.environ, gh_args, quota_root(os.environ))
        elif rest_read and os.environ.get("HSTACK_GH_APP", "").strip() != "0":
            print(f"hstack/gh-app: gh_app_token.py cannot be loaded ({type(APP_ERROR).__name__}: {APP_ERROR}); "
                  "this call uses the user's gh token", file=sys.stderr)
        return admitted(real_gh, gh_args, klass, rest_read, rest_read and klass != "critical")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
