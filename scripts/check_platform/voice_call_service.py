"""``host`` row ``voice_call_service``: is the voice call bridge's launchd service up? (voice-call PR 6)

The bridge (``python -m hstack.voice_call.call serve``) answers the operator's Telegram calls; until 2026-12-08 it
ran in a session's background shell and died with that session, and no row said so. Since voice-call PR 6 it runs as
the LaunchAgent ``com.hstack.voice-call`` (``python -m hstack.voice_call.service install``), reconnects by itself, and
rewrites a heartbeat file at least once a minute: its state (``starting``, ``connected``, ``reconnecting``,
``refused``, ``stopped``) and since when, the class of its last error, the installed telethon, py-tgcalls and ntgcalls
and their drift from the pins, the last call's end and result. Never a secret, a phone number or a message. Writer
and format: ``hstack.voice_call.canary`` (this board imports nothing from hstack, so it reads the file itself; change
both together).

One row, read-only (it reads two files, runs ``security find-generic-password -s <service>`` WITHOUT ``-w``, so no
secret is ever read, and ``launchctl print``; it never loads, restarts or changes anything):

- NA off macOS (no command is run), and when the bridge is not configured on this host: no call config file, or no
  Keychain item for the session;
- FAIL when the LaunchAgent is not loaded, the heartbeat is missing or older than :data:`STALE_MINUTES` minutes, it
  reports a version drift, or its state is ``refused`` or ``stopped``, each naming the action; and when launchd runs
  no process for it (its restart throttle after an exit) or runs another pid than the heartbeat names, so the
  heartbeat of a bridge that just died never reads as the live one;
- FAIL when the heartbeat names another hstack commit than the pin of the versioned install
  (``~/.hstack/voice/versions/current.json``, written by ``python -m hstack.voice_call.deploy``);
- WARN while it has been reconnecting for more than :data:`RECONNECT_WARN_MINUTES` minutes, when there is no pin
  (an unversioned install: what it runs is not recorded), and when the last deploy failed its canary (selftest-audio,
  the pin check, or no connected heartbeat after the switch) and was rolled back;
- UNKNOWN when ``launchctl`` or ``security`` cannot answer, or the heartbeat is malformed;
- PASS otherwise; its value names the commit, the reconnects and the last call.

Defaults in code, each overridable by an environment variable of the board's run: the call config
(``HSTACK_VOICE_CALL_CONFIG``), the pin (``HSTACK_VOICE_CALL_PIN``, set it when ``service.workdir`` moves it),
the heartbeat (``HSTACK_VOICE_CALL_HEARTBEAT``, set it when the call config's ``service.heartbeat`` moves it), the
label (``HSTACK_VOICE_CALL_LABEL``) and the Keychain service (``HSTACK_VOICE_CALL_KEYCHAIN_SERVICE``).
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
from collections.abc import Callable
from datetime import datetime, timedelta

from check_platform.context import Context, expand, guarded, parse_instant, run_command
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "host"
PLACE = 190
ROW = "voice_call_service"
STALE_MINUTES = 5
RECONNECT_WARN_MINUTES = 10
DEFAULTS = {"HSTACK_VOICE_CALL_CONFIG": "~/.hstack/voice/call.yaml",
            "HSTACK_VOICE_CALL_HEARTBEAT": "~/.hstack/voice/heartbeat.json",
            "HSTACK_VOICE_CALL_LABEL": "com.hstack.voice-call",
            "HSTACK_VOICE_CALL_KEYCHAIN_SERVICE": "hstack-voice-telegram-session",
            "HSTACK_VOICE_CALL_PIN": "~/.hstack/voice/versions/current.json"}
# The service log (``service.log`` in the call config): named by file and folder, as the operator reads it.
LOG = "the service log, hstack-voice-call.log in ~/Library/Logs (service.log)"
PYTHON = "~/.hstack/voice/venv/bin/python"
DEPLOY = f"{PYTHON} -m hstack.voice_call.deploy install --repo <hstack checkout> --ref"
SHORT = 12
# ``security``: the item does not exist.
ITEM_NOT_FOUND = 44
# ``launchctl print``: no such service (the documented absent codes); any other failure is a failed query.
NOT_LOADED_CODES = (3, 113)
_PID = re.compile(r"^\s*pid = (\d+)\s*$", re.MULTILINE)
TARGET = (f"LaunchAgent loaded, heartbeat under {STALE_MINUTES} min with no version drift, the pinned commit, its "
          f"canary passed, not refused or stopped, not reconnecting for over {RECONNECT_WARN_MINUTES} min")


def _setting(name: str) -> str:
    return os.environ.get(name) or DEFAULTS[name]


def _program(name: str) -> str:
    found = shutil.which(name)
    if found is None:
        raise MeasureError(name, f"{name} is not on this host's PATH (the bridge's service is macOS only)")
    return found


def _has_session(service: str) -> bool:
    """Whether the Keychain holds the session item; its attributes only, never its secret (no ``-w``)."""
    argv = [_program("security"), "find-generic-password", "-s", service]
    proc = run_command(argv, timeout=30.0)
    if proc.returncode not in (0, ITEM_NOT_FOUND):
        raise MeasureError(" ".join(argv), f"exit {proc.returncode}: {proc.stderr.strip()[-200:]}")
    return proc.returncode == 0


def _launchd(label: str) -> tuple[bool, int | None]:
    """Whether launchd has ``label`` loaded, and the pid it runs for it (None: loaded, nothing running)."""
    argv = [_program("launchctl"), "print", f"gui/{os.getuid()}/{label}"]
    proc = run_command(argv, timeout=30.0)
    if proc.returncode in NOT_LOADED_CODES:
        return False, None
    if proc.returncode != 0:
        raise MeasureError(" ".join(argv), f"exit {proc.returncode}: {proc.stderr.strip()[-200:]}")
    found = _PID.search(proc.stdout)
    return True, int(found.group(1)) if found else None


def _row(status: Status, value: str, evidence: tuple[str, ...], action: str = "") -> Row:
    return Row(ROW, SECTION, status, value[:VALUE_CHARS], TARGET, evidence, action=action)


def _minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


def _instant(beat: dict[str, object], key: str, path: str) -> datetime:
    value = beat.get(key)
    try:
        return parse_instant(str(value))
    except ValueError as exc:
        raise MeasureError(f"read {path}", f"{key} is {value!r}: {exc}") from exc


def _read_beat(path: str, ctx: Context) -> dict[str, object] | None:
    try:
        beat: object = json.loads(expand(path, ctx.home).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(beat, dict):
        raise MeasureError(f"read {path}", "it is not a JSON object")
    return beat


def grade_beat(beat: dict[str, object], label: str, pid: int | None, path: str,
               ctx: Context) -> tuple[Status, str, str]:
    """``(status, value, action)`` of a loaded service from its heartbeat and the pid launchd runs for it."""
    restart = f"read {LOG}, fix what it names, then `launchctl kickstart -k gui/$UID/{label}`"
    age = ctx.now - _instant(beat, "updated_at", path)
    since = ctx.now - _instant(beat, "state_since", path)
    state, error = beat.get("state"), beat.get("last_error")
    if age > timedelta(minutes=STALE_MINUTES):
        return Status.FAIL, f"heartbeat {_minutes(age)} min old (state {state}): the bridge is hung or dead", restart
    if beat.get("version_drift"):
        return (Status.FAIL, f"version drift, serve refused: {beat.get('version_drift')}",
                f"reinstall the voice venv: {PYTHON} -m pip install '<hstack checkout>[voice-tts,voice-call]', then "
                f"`launchctl kickstart -k gui/$UID/{label}`")
    if state in ("refused", "stopped"):
        return Status.FAIL, f"serve {state} (last error {error}); launchd restarts it every throttle", restart
    if pid is None or beat.get("pid") != pid:
        running = "no process" if pid is None else f"pid {pid}"
        return (Status.FAIL, f"launchd runs {running} for {label} but the heartbeat is from pid {beat.get('pid')}: "
                "the bridge exited (launchd's restart throttle) or has not started yet", restart)
    if state == "reconnecting" and since > timedelta(minutes=RECONNECT_WARN_MINUTES):
        return (Status.WARN, f"reconnecting to Telegram for {_minutes(since)} min ({beat.get('reconnects')} "
                f"reconnects, last error {error})", f"check this host's network path to Telegram; read {LOG}")
    last = beat.get("last_call")
    return (Status.PASS, f"{state} since {_minutes(since)} min, pid {beat.get('pid')}, version "
            f"{str(beat.get('version'))[:SHORT]}, {beat.get('reconnects')} reconnects, last call {last}", "")


def grade_version(beat: dict[str, object], pin: dict[str, object] | None,
                  pin_path: str) -> tuple[Status, str, str] | None:
    """What the pin of the versioned install says about the heartbeat's commit and the last canary; None: fine."""
    if pin is None:
        return (Status.WARN, f"unversioned install (no pin {pin_path}): the commit it runs is not recorded",
                f"move it to a versioned install: `{DEPLOY} origin/main` (refuses during a call)")
    commit, canary = pin.get("commit"), pin.get("canary")
    if commit and beat.get("version") != commit:
        return (Status.FAIL, f"the bridge runs version {beat.get('version')}, the pin is {str(commit)[:SHORT]}",
                f"`{DEPLOY} {commit}` (refuses during a call), or read {LOG}")
    if isinstance(canary, dict) and canary.get("result") == "FAIL":
        return (Status.WARN, f"the last deploy of {str(canary.get('commit'))[:SHORT]} failed its canary "
                f"({str(canary.get('why'))[-80:]}); still on {str(commit)[:SHORT]}",
                "read the deploy output, fix what it names, then deploy again")
    return None


def _measure(ctx: Context) -> Row:
    config, beat_path = _setting("HSTACK_VOICE_CALL_CONFIG"), _setting("HSTACK_VOICE_CALL_HEARTBEAT")
    label, service = _setting("HSTACK_VOICE_CALL_LABEL"), _setting("HSTACK_VOICE_CALL_KEYCHAIN_SERVICE")
    if not expand(config, ctx.home).is_file():
        return _row(Status.NA, f"the voice call bridge is not configured on this host (no {config})", (config,))
    if not _has_session(service):
        return _row(Status.NA, f"the voice call bridge is not logged in (no Keychain item {service})", (config,))
    evidence = (f"launchctl print gui/<uid>/{label}", beat_path)
    loaded, pid = _launchd(label)
    if not loaded:
        return _row(Status.FAIL, f"LaunchAgent {label} is not loaded: no call is answered", evidence,
                    f"install it: `{PYTHON} -m hstack.voice_call.service install` (it backs up any plist it replaces)")
    beat = _read_beat(beat_path, ctx)
    if beat is None:
        return _row(Status.FAIL, f"{label} is loaded but wrote no heartbeat {beat_path}", evidence,
                    f"read {LOG}; an hstack in the voice venv older than voice-call PR 6 writes none: "
                    "reinstall it")
    status, value, action = grade_beat(beat, label, pid, beat_path, ctx)
    if status in (Status.PASS, Status.WARN):
        pin_path = _setting("HSTACK_VOICE_CALL_PIN")
        version = grade_version(beat, _read_beat(pin_path, ctx), pin_path)
        if version is not None and (version[0] is Status.FAIL or status is Status.PASS):
            status, value, action = version
    return _row(status, value, evidence, action)


def collect(ctx: Context, *, system: Callable[[], str] = platform.system) -> list[Row]:
    """The row; off macOS it is NA and runs no command (no Keychain, no launchd there)."""
    host = system()
    if host != "Darwin":
        return [_row(Status.NA, f"the voice call service is a macOS LaunchAgent; this host is {host}", ())]
    return guarded(ROW, SECTION, TARGET, lambda: _measure(ctx))
