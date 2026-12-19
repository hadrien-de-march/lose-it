"""Split out of ``hstack_frontend`` to keep both under the size cap (#1489); ``hstack_frontend`` re-
exports these names.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import stat

# The repo's mypy is configured strict + ``disallow_any_explicit``, so
# we model the daemons' on-disk JSON schema with ``object`` instead of
# ``Any``. Callers narrow each field with ``isinstance``/``str()``
# casts before using it. This keeps the boundary explicit and refuses
# accidental "this field is whatever GitHub gave us" patterns.
_JSON = dict[str, object]


_PORT_DEFAULT = 8765


_BIND_HOST = "127.0.0.1"


_LOG_TAIL_LINES = 50


_LOG_VISIBLE_LINES = 5


_REFRESH_MS = 10_000


_CODEX_ROOT_ENV = "HSTACK_FRONTEND_CODEX_ROOT"


_CLAUDE_ROOT_ENV = "HSTACK_FRONTEND_CLAUDE_ROOT"


_WORKTREE_ROOT_ENV = "HSTACK_FRONTEND_WORKTREE_ROOT"


_NOISE_PATTERNS: tuple[str, ...] = (
    "Orphan reaper no-op:",
    "orphan reaper no-op:",
)


_CLAUDE_PR_NUMBER_RE = re.compile(r"PR #(\d+)")


_CLAUDE_USER_REPLY_SEEN = "saw a real user reply after USER DECISION REQUIRED"


_CLAUDE_RETRY_REOPENED = "reopening the CI_FAILED retry budget from exhausted state"


_CLAUDE_RETRY_REOPEN_FAILED = "could not clear exhausted retry state"


_DECISION_REQUIRED_PREFIX = "USER DECISION REQUIRED:"


_CLAUDE_BLOCKED_REASON_DEFAULT = f"{_DECISION_REQUIRED_PREFIX} pending operator input"


def _as_int(value: object, default: int = 0) -> int:
    """Coerce a JSON-typed value to ``int``; fall back to ``default``.

    The codex daemon writes its per-PR state via ``json.dump``, but
    legacy entries (read by ``_legacy_pr_state_path``) store every
    field as a string. Both must coerce cleanly without raising.
    """

    if isinstance(value, bool):  # bool is an int subclass; treat as not-int
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    if isinstance(value, float):
        return int(value)
    return default


def _as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return default
    return default


def _as_str(value: object, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return str(value)


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes"}
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def _record_read_error(
    path: str,
    *,
    read_errors: list[_JSON] | None,
    error_prefix: str,
    detail: str,
) -> None:
    _append_read_error(read_errors, path, f"{error_prefix}: {detail}")


def _append_read_error(read_errors: list[_JSON] | None, path: str, error: str) -> None:
    """Record ``error`` against ``path`` when the caller collects read errors."""
    if read_errors is not None:
        read_errors.append({"path": path, "error": error})


def _record_os_error(path: str, read_errors: list[_JSON] | None, error_prefix: str, exc: OSError) -> None:
    _record_read_error(path, read_errors=read_errors, error_prefix=error_prefix, detail=f"{type(exc).__name__}: {exc}")


def _read_text(
    path: str,
    limit_bytes: int | None = None,
    *,
    read_errors: list[_JSON] | None = None,
    error_prefix: str = "read error",
) -> str | None:
    """Read ``path`` as text; optionally cap reads at ``limit_bytes``.

    State JSON must be read whole so oversized ``pr_<n>.json`` files do
    not disappear from the dashboard, while log readers can opt into a
    byte cap that tails the file's end. Any transient read failure
    returns ``None`` so the next poll can retry cleanly instead of
    surfacing a 500.
    """

    try:
        if limit_bytes is None:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return fh.read()
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit_bytes))
            data = fh.read()
            if size > limit_bytes:
                first_newline = data.find(b"\n")
                if first_newline != -1:
                    data = data[first_newline + 1 :]
            return data.decode("utf-8", errors="replace")
    except OSError as exc:
        _record_os_error(path, read_errors, error_prefix, exc)
        return None


def _file_kind_name(mode: int) -> str:
    if stat.S_ISDIR(mode):
        return "directory"
    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISCHR(mode):
        return "character device"
    if stat.S_ISBLK(mode):
        return "block device"
    return "non-regular file"


def _read_optional_regular_text(
    path: str,
    *,
    read_errors: list[_JSON] | None = None,
    error_prefix: str = "read error",
) -> str | None:
    """Read ``path`` if present and regular; skip only FileNotFoundError.

    ``worktree_path`` is optional inside a stale lock dir, so a missing
    file is silent. Everything else remains operator-actionable. Open
    non-blocking and inspect the opened fd before reading so FIFOs,
    directories, symlinks, and other special files cannot hang the
    dashboard.
    """

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    nofollow_flag = getattr(os, "O_NOFOLLOW", 0)
    if nofollow_flag:
        flags |= nofollow_flag
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        _record_os_error(path, read_errors, error_prefix, exc)
        return None
    return _read_regular_fd(fd, path, read_errors=read_errors, error_prefix=error_prefix)


def _read_regular_fd(fd: int, path: str, *, read_errors: list[_JSON] | None, error_prefix: str) -> str | None:
    """Read the open ``fd`` when it is a regular file; always closes it."""
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            _record_read_error(
                path,
                read_errors=read_errors,
                error_prefix=error_prefix,
                detail=f"expected regular file, got {_file_kind_name(mode)}",
            )
            return None
        fh = os.fdopen(fd, "r", encoding="utf-8", errors="replace")
        fd = -1
        with fh:
            return fh.read()
    except OSError as exc:
        _record_os_error(path, read_errors, error_prefix, exc)
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _read_json(
    path: str,
    *,
    read_errors: list[_JSON] | None = None,
    record_read_failure: bool = False,
) -> _JSON | None:
    """Parse ``path`` as JSON. Returns ``None`` on missing/corrupt files."""

    text = _read_text(
        path, read_errors=read_errors if record_read_failure else None
    )
    if text is None:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        _append_read_error(
            read_errors, path, f"JSON decode error at line {exc.lineno}, column {exc.colno}: {exc.msg}"
        )
        return None
    if not isinstance(parsed, dict):
        _append_read_error(read_errors, path, f"expected top-level object, got {type(parsed).__name__}")
        return None
    return parsed


def _file_mtime(path: str) -> float | None:
    """Return ``path``'s mtime in epoch seconds, or ``None``."""

    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _pid_running(pid: int) -> bool:
    """Return True iff ``pid`` exists on the current host.

    Linux/macOS only — ``signal 0`` is a no-op probe. Permission
    denied (``PermissionError``) means the process exists but is not
    owned by us; treat as running for the dashboard.
    """

    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _humanize_age(seconds: float | None) -> str:
    """Render an age in compact form (``"8s ago"``/``"4m ago"``)."""

    if seconds is None:
        return "unknown"
    if seconds < 0:
        return "in the future"
    if seconds < 60:
        return f"{int(seconds)}s ago"
    if seconds < 3_600:
        return f"{int(seconds / 60)}m ago"
    if seconds < 86_400:
        return f"{int(seconds / 3600)}h ago"
    return f"{int(seconds / 86_400)}d ago"


def _parse_iso8601(text: str) -> _dt.datetime | None:
    """Parse an ISO-8601 timestamp; return ``None`` on failure.

    The codex daemon's ``last_pulse`` writes ``{"pulse": "<iso>"}``;
    the claude daemon's ``last_pulse`` is a bare ISO string. Be
    permissive with the trailing ``Z`` shortcut.
    """

    candidate = text.strip()
    if not candidate:
        return None
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        return _dt.datetime.fromisoformat(candidate)
    except ValueError:
        return None


def _now_utc() -> _dt.datetime:
    return _dt.datetime.now(tz=_dt.UTC)


def _age_seconds_from_iso(text: str) -> float | None:
    parsed = _parse_iso8601(text)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.UTC)
    return (_now_utc() - parsed).total_seconds()


def _tail_lines(text: str, count: int) -> list[str]:
    """Return the last ``count`` non-empty lines of ``text``."""

    lines = [ln for ln in text.splitlines() if ln.strip()]
    return lines[-count:] if lines else []


def _is_noise(line: str) -> bool:
    return any(needle in line for needle in _NOISE_PATTERNS)


def _signal_lines(text: str | None, limit: int) -> list[str]:
    """Tail the last ``limit`` non-noise lines from a daemon log."""

    if not text:
        return []
    keep: list[str] = []
    for line in reversed(text.splitlines()):
        if not line.strip() or _is_noise(line):
            continue
        keep.append(line)
        if len(keep) >= limit:
            break
    return list(reversed(keep))
