#!/usr/bin/env python3
"""Prove a Codex account still has WEEKLY plan headroom before a reviewer rung spends on it.

OPERATOR RULING 2026-10-05: codex is used up to the weekly limit and never on
extra credits. The weekly limit is checked before each use, and codex runs only
while more than 5% of it is left.

A ChatGPT-plan Codex account that has spent its weekly allowance keeps answering
``codex exec`` by drawing on purchased credits. Measured that day: the usage
endpoint reported ``used_percent: 100`` on the 604800-second window with
``credits.has_credits: true`` while reviews were still being served. This helper
asks the account's own usage endpoint first, so the cascade can skip the rung
WITHOUT invoking the CLI at all.

Three verdicts, three exit codes (``2`` is a usage/configuration error):

* ``USABLE`` (0): weekly headroom is STRICTLY above the threshold.
* ``EXHAUSTED_WEEKLY`` (10): headroom is at or below it, 100 % used included.
* ``UNPROVABLE`` (11): the reading could not be obtained or trusted. Callers
  FAIL CLOSED on it; it is not proof that the quota is spent.

Headroom is ``100 - used_percent`` of the WEEKLY window, identified by its
length (``limit_window_seconds == 604800``), never by its position: it is the
primary window on some plans and the secondary one, behind a 5-hour primary, on
others.

The access token is read from ``<codex-home>/auth.json`` and sent in a request
header, never printed, never in argv. After a 401 the sibling ``codex_token_refresh.py``
refreshes it as the Codex CLI does (no model call, no credit; hstack#6072) and the usage is read
once more; a refused refresh stays ``UNPROVABLE`` (``http_401``) naming the re-login command.

``--format headroom`` prints the bare headroom percent of a reading (the summary
line when there is none), under the same exit codes: ``agent-review.sh`` picks
the Codex review model from it (OPERATOR RULING 2026-11-20, the low-headroom
model), from the same cached reading the gate used.
"""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import math
import os
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Final

USAGE_URL: Final = "https://chatgpt.com/backend-api/wham/usage"
WEEKLY_WINDOW_SECONDS: Final = 604800
THRESHOLD_ENV_VAR: Final = "AGENT_REVIEW_CODEX_MIN_WEEKLY_HEADROOM_PERCENT"
DEFAULT_THRESHOLD_PERCENT: Final = 5.0
HTTP_TIMEOUT_SECONDS: Final = 10.0
#: The usage payload measured 2026-10-05 is ~2 kB; anything far beyond that is not this endpoint.
MAX_RESPONSE_BYTES: Final = 1_000_000
REFRESHER_FILE: Final = "codex_token_refresh.py"

USABLE: Final = "USABLE"
EXHAUSTED_WEEKLY: Final = "EXHAUSTED_WEEKLY"
UNPROVABLE: Final = "UNPROVABLE"
EXIT_CODES: Final[dict[str, int]] = {USABLE: 0, EXHAUSTED_WEEKLY: 10, UNPROVABLE: 11}
EXIT_USAGE_ERROR: Final = 2

#: ``(status, body)`` for any HTTP answer; raises ``OSError`` when no answer arrived.
Fetch = Callable[[str, str, float], tuple[int, bytes]]
#: ``codex_token_refresh.Post``: ``(url, form body, timeout) -> (status, body)``.
Post = Callable[[str, bytes, float], tuple[int, bytes]]
Verdict = dict[str, object]


class ThresholdError(ValueError):
    """The configured threshold is not a percentage this gate can apply."""


class _UnprovableError(Exception):
    """The weekly headroom cannot be proven; ``cause`` is a stable machine token."""

    def __init__(self, cause: str, detail: str) -> None:
        super().__init__(detail)
        self.cause = cause
        self.detail = detail


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the bearer token to a host this gate did not pin."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


def parse_threshold(raw: str | None) -> float:
    """The headroom floor in percent: a finite number in ``[0, 100)``, default 5."""
    if raw is None or raw.strip() == "":
        return DEFAULT_THRESHOLD_PERCENT
    try:
        value = float(raw.strip())
    except ValueError:
        raise ThresholdError(f"{THRESHOLD_ENV_VAR}={raw!r} is not a number") from None
    if not math.isfinite(value) or not 0.0 <= value < 100.0:
        raise ThresholdError(
            f"{THRESHOLD_ENV_VAR}={raw!r} is out of range: expected a percentage with "
            "0 <= value < 100 (the rung is used only while its weekly headroom is ABOVE it)"
        )
    return value


def fetch_usage(access_token: str, account_id: str, timeout: float) -> tuple[int, bytes]:
    """One GET to the pinned usage endpoint, TLS verified, redirects refused."""
    request = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "ChatGPT-Account-Id": account_id,
            "Accept": "application/json",
            "User-Agent": "codex-weekly-headroom-gate/1",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_NoRedirects())
    try:
        with opener.open(request, timeout=timeout) as response:
            return int(response.status), response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""


def _load_auth(auth_path: Path) -> dict[str, object]:
    try:
        raw = auth_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise _UnprovableError("auth_missing", "the auth file does not exist") from None
    except OSError as exc:
        raise _UnprovableError("auth_unreadable", f"the auth file cannot be read ({type(exc).__name__})") from None
    try:
        auth = json.loads(raw)
    except ValueError:
        raise _UnprovableError("auth_malformed", "the auth file is not valid JSON") from None
    if not isinstance(auth, dict):
        raise _UnprovableError("auth_malformed", "the auth file is not a JSON object")
    return auth


def _chatgpt_credentials(auth: dict[str, object]) -> tuple[str, str]:
    """``(access_token, account_id)`` of a ChatGPT-plan login, or UNPROVABLE naming why not."""
    tokens = auth.get("tokens")
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    account = tokens.get("account_id") if isinstance(tokens, dict) else None
    if isinstance(token, str) and token and isinstance(account, str) and account:
        return token, account
    mode = auth.get("auth_mode")
    if auth.get("OPENAI_API_KEY") or (
        isinstance(mode, str) and mode.lower() not in ("", "chatgpt")
    ):
        raise _UnprovableError(
            "api_key_billed",
            "the login is API-key billed (no ChatGPT plan tokens), so it has no weekly plan "
            "window and every call is metered spend",
        )
    raise _UnprovableError(
        "auth_incomplete",
        "the auth file carries no tokens.access_token / tokens.account_id (logged out?)",
    )


def _weekly_window(payload: object) -> dict[str, object]:
    rate_limit = payload.get("rate_limit") if isinstance(payload, dict) else None
    if not isinstance(rate_limit, dict):
        raise _UnprovableError("payload_malformed", "the usage payload has no rate_limit object")
    for key in ("primary_window", "secondary_window"):
        window = rate_limit.get(key)
        if isinstance(window, dict) and window.get("limit_window_seconds") == WEEKLY_WINDOW_SECONDS:
            return {**window, "_position": key}
    raise _UnprovableError(
        "no_weekly_window",
        f"the usage payload carries no {WEEKLY_WINDOW_SECONDS}-second (weekly) window",
    )


def _used_percent(window: dict[str, object]) -> float:
    used = window.get("used_percent")
    if isinstance(used, bool) or not isinstance(used, (int, float)):
        raise _UnprovableError(
            "used_percent_not_numeric", "the weekly window's used_percent is not a number"
        )
    if not math.isfinite(used) or used < 0:
        raise _UnprovableError(
            "used_percent_not_numeric", "the weekly window's used_percent is not a usable number"
        )
    return float(used)


def _reset_iso(window: dict[str, object]) -> str | None:
    reset = window.get("reset_at")
    if isinstance(reset, bool) or not isinstance(reset, (int, float)) or not math.isfinite(reset):
        return None
    try:
        return dt.datetime.fromtimestamp(reset, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def _no_answer(exc: OSError) -> str:
    return "timed out" if "timed out" in str(exc).lower() else type(exc).__name__


def _fetch_status_and_body(token: str, account: str, fetch: Fetch, timeout: float) -> tuple[int, bytes]:
    """The endpoint's answer. When none arrived it is asked once more: the read is free, the rung is lost without it."""
    try:
        return fetch(token, account, timeout)
    except OSError as exc:  # said now: the gate of agent-review.sh logs a line that holds "asked again"
        print(f"asked again, the first question had no answer ({_no_answer(exc)});", file=sys.stderr, flush=True)
    try:
        return fetch(token, account, timeout)
    except TimeoutError:
        raise _UnprovableError("timeout", f"the usage endpoint did not answer in {timeout:g}s, asked twice") from None
    except OSError as exc:
        why = f"the usage endpoint could not be reached ({_no_answer(exc)}), asked twice"
        raise _UnprovableError("network_error", why) from None


def _refreshed_token(auth_path: Path, stale: str, timeout: float, post: Post | None) -> tuple[str, str]:
    """A refreshed token and the re-login hint after a 401 (hstack#6072); the sibling loads by PATH only."""
    path = Path(__file__).with_name(REFRESHER_FILE)
    spec = importlib.util.spec_from_file_location("codex_token_refresh", path) if path.is_file() else None
    if spec is None or spec.loader is None:
        raise _UnprovableError("http_401", f"the usage endpoint answered HTTP 401 and {REFRESHER_FILE} is missing "
                                           "beside this gate to refresh the token; `codex login` under that home does")
    refresher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(refresher)
    try:
        token: str = refresher.refresh(auth_path, stale, post=post or refresher.post_form, timeout=timeout)
    except refresher.RefreshError as exc:
        raise _UnprovableError(exc.cause, exc.reason) from None
    hint: str = refresher.relogin_hint()
    return token, hint


def _read_usage(auth_path: Path, fetch: Fetch, timeout: float, post: Post | None) -> dict[str, object]:
    token, account = _chatgpt_credentials(_load_auth(auth_path))
    status, body = _fetch_status_and_body(token, account, fetch, timeout)
    if status == 401:
        token, hint = _refreshed_token(auth_path, token, timeout, post)
        status, body = _fetch_status_and_body(token, account, fetch, timeout)
        if status == 401:
            raise _UnprovableError("http_401", f"the usage endpoint still answered HTTP 401 after a refresh; {hint}")
    if status != 200:
        raise _UnprovableError(f"http_{status}", f"the usage endpoint answered HTTP {status}")
    if len(body) > MAX_RESPONSE_BYTES:
        raise _UnprovableError("payload_malformed", "the usage payload is larger than this endpoint returns")
    try:
        payload = json.loads(body.decode("utf-8"))
    except ValueError:
        raise _UnprovableError("payload_malformed", "the usage payload is not valid JSON") from None
    if not isinstance(payload, dict):
        raise _UnprovableError("payload_malformed", "the usage payload is not a JSON object")
    return payload


def _reading(payload: dict[str, object], window: dict[str, object], used: float) -> Verdict:
    """The measured fields of a trusted reading (no verdict yet)."""
    rate_limit = payload.get("rate_limit")
    plan = payload.get("plan_type")
    return {
        "used_percent": used,
        "headroom_percent": 100.0 - used,
        "weekly_window": window["_position"],
        "reset_at": _reset_iso(window),
        "plan_type": plan if isinstance(plan, str) else None,
        "limit_reached": rate_limit.get("limit_reached") if isinstance(rate_limit, dict) else None,
    }


def evaluate(
    codex_home: Path,
    *,
    rung: str,
    threshold_percent: float,
    fetch: Fetch = fetch_usage,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    post: Post | None = None,
) -> Verdict:
    """The verdict for one Codex home: one answered usage read, after a 401 one refresh and one more; never raises."""
    auth_path = codex_home / "auth.json"
    base: Verdict = {
        "rung": rung,
        "auth_path": str(auth_path),
        "threshold_percent": threshold_percent,
    }
    try:
        payload = _read_usage(auth_path, fetch, timeout, post)
        window = _weekly_window(payload)
        used = _used_percent(window)
    except _UnprovableError as exc:
        return {**base, "verdict": UNPROVABLE, "cause": exc.cause, "detail": exc.detail}
    usable = 100.0 - used > threshold_percent
    return {
        **base,
        "verdict": USABLE if usable else EXHAUSTED_WEEKLY,
        **_reading(payload, window, used),
    }


def _pct(value: object) -> str:
    return f"{float(str(value)):.3f}".rstrip("0").rstrip(".")


def summarize(verdict: Verdict) -> str:
    """One human line for the cascade.

    The reading sits in parentheses right after ``resets at <time>`` with no ``;`` in between on
    purpose: the cascade's ``provider_reset_hint`` lifts that phrase up to the next ``;`` into the
    healthcheck WARN, so the WARN carries used %, headroom % and threshold without a second parser.
    """
    rung = verdict["rung"]
    if verdict["verdict"] == UNPROVABLE:
        return (
            f"cannot prove weekly headroom; refusing to risk extra credits — rung '{rung}', "
            f"auth {verdict['auth_path']}: {verdict['detail']} [{verdict['cause']}]"
        )
    reading = (
        f"resets at {verdict.get('reset_at') or 'an unstated time'} "
        f"(used {_pct(verdict['used_percent'])}%, headroom {_pct(verdict['headroom_percent'])}%, "
        f"threshold {_pct(verdict['threshold_percent'])}%); plan {verdict.get('plan_type') or 'unstated'}"
    )
    if verdict["verdict"] == USABLE:
        return f"weekly headroom is above the threshold; {reading}"
    return (
        f"weekly headroom is at or below the threshold, so rung '{rung}' is NOT invoked and "
        f"spends no extra credits; {reading}"
    )


def render(verdict: Verdict, output_format: str) -> str:
    """The ``--format`` output: the JSON verdict, the summary line, or the bare headroom percent."""
    if output_format == "json":
        return json.dumps(verdict, sort_keys=True)
    if output_format == "headroom" and verdict["verdict"] != UNPROVABLE:
        return _pct(verdict["headroom_percent"])
    return summarize(verdict)


def _cached(cache_file: Path | None, rung: str, threshold: float, auth_path: str) -> Verdict | None:
    """A verdict this run already obtained for the same rung, home and threshold, else None."""
    if cache_file is None or not cache_file.is_file():
        return None
    try:
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cached, dict) or cached.get("verdict") not in EXIT_CODES:
        return None
    key = (cached.get("rung"), cached.get("threshold_percent"), cached.get("auth_path"))
    return cached if key == (rung, threshold, auth_path) else None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--codex-home", required=True, help="the rung's CODEX_HOME (holds auth.json)"
    )
    parser.add_argument(
        "--rung", default="codex", help="the reviewer rung name, for the report only"
    )
    parser.add_argument("--format", choices=("json", "summary", "headroom"), default="json")
    parser.add_argument(
        "--cache-file",
        help="reuse the verdict stored here by an earlier call in the same run (one request per rung)",
    )
    return parser


def main(argv: list[str] | None = None, *, fetch: Fetch = fetch_usage, post: Post | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        threshold = parse_threshold(os.environ.get(THRESHOLD_ENV_VAR))
    except ThresholdError as exc:
        print(f"codex_weekly_headroom: {exc}", file=sys.stderr)
        return EXIT_USAGE_ERROR
    if not args.codex_home.strip():
        print("codex_weekly_headroom: --codex-home is empty", file=sys.stderr)
        return EXIT_USAGE_ERROR
    home = Path(args.codex_home)
    cache_file = Path(args.cache_file) if args.cache_file else None
    verdict = _cached(cache_file, args.rung, threshold, str(home / "auth.json"))
    if verdict is None:
        verdict = evaluate(home, rung=args.rung, threshold_percent=threshold, fetch=fetch, post=post)
        if cache_file is not None:
            cache_file.write_text(json.dumps(verdict), encoding="utf-8")
    print(render(verdict, args.format))
    return EXIT_CODES[str(verdict["verdict"])]


if __name__ == "__main__":
    sys.exit(main())
