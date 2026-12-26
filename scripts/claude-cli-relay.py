#!/usr/bin/env python3
"""Host-side HTTP relay for the ``claude`` CLI.

Runs on a macOS host and exposes a single POST endpoint that the
backend container (``CliClaudeRelayProvider``) calls to route chat
completions through the locally-installed ``claude`` CLI. The relay
subprocess-execs ``claude --print --output-format text --model X
--allowedTools ""`` under the host user — which means the CLI keeps
its normal macOS Keychain access and refreshed OAuth tokens work
end-to-end even when the backend lives inside a Linux container that
cannot reach Keychain.

Why this exists: ``claude-code`` on macOS stores its refreshed access
token in the Keychain under ``"Claude Code-credentials"``. The
``~/.claude/.credentials.json`` file on disk holds only the initial
OAuth seed. Our docker-compose bind-mounts that dir into the backend
container, but Keychain is unreachable from inside the container, so
the in-container CLI 401s on every call. The relay side-steps that by
keeping the CLI on the host.

Protocol
--------

POST /complete
    Request body (JSON):
        { "model": "claude-opus-4-7", "prompt": "<full prompt>",
          "timeout": 60.0 }
    Response body (JSON):
        { "content": "<stripped stdout>" }
    Error responses:
        { "error": "<human-readable message>" } with status 4xx / 5xx.

GET /healthz
    Returns ``{"ok": true}`` when the CLI binary is discoverable, else
    ``{"ok": false, "error": "..."}`` with status 503.

The relay binds to 127.0.0.1 only — it must never accept requests from
outside the host. When the backend container calls this address via
``host.docker.internal`` Docker forwards it to the host's loopback
interface, preserving the bind-to-localhost invariant.

Launch
------

Foreground::

    python3 scripts/claude-cli-relay.py

Systemd-style long-running (recommended on macOS via launchd):
see ``scripts/claude-cli-relay.md`` for a sample plist.

No external dependencies beyond the Python stdlib.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

logger = logging.getLogger("claude-cli-relay")

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8124
_MAX_BODY_BYTES = 4 * 1024 * 1024  # 4 MiB — benchmark prompts are << this
_CLI_BINARY = "claude"

# Quota / rate / auth signals on the CLI's stdout/stderr that indicate
# the primary subscription's token can no longer serve the request.
# When matched AND ``CLAUDE_CODE_OAUTH_TOKEN_FALLBACK`` is set, the
# relay retries the same request once with the fallback token before
# returning 502 to the caller. Mirrors the cascade pattern used by
# ``scripts/agent-review.sh``'s ``invoke_claude``. Narrow on purpose —
# non-quota failures (network blip, malformed prompt) should NOT
# silently consume the fallback subscription's quota. (hstack#512)
_RATE_LIMIT_RE = re.compile(
    r"rate.?limit|usage.?limit|quota|monthly.?limit|hour(?:ly)?.?limit|"
    r"hit your limit|too many|429|reset",
    re.IGNORECASE,
)


def _run_claude(
    cli_args: list[str],
    prompt: str,
    timeout: float,
    env_extra: dict[str, str] | None,
) -> subprocess.CompletedProcess[str]:
    """Single ``claude`` subprocess invocation.

    Wraps ``subprocess.run`` so the primary and fallback paths share
    one code path. ``env_extra`` overlays additional env vars on top
    of ``os.environ`` (used to swap in
    ``CLAUDE_CODE_OAUTH_TOKEN_FALLBACK`` on the retry).
    """
    env = os.environ.copy()
    # The agent wrapper drops a login it is not told to keep, and says nothing on the stderr read below.
    env["HSTACK_AGENT_KEEP_VARIABLES"] = "CLAUDE_CODE_OAUTH_TOKEN ANTHROPIC_API_KEY"
    if env_extra is not None:
        env.update(env_extra)
    return subprocess.run(
        cli_args,
        input=prompt,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def _looks_like_quota_failure(completed: subprocess.CompletedProcess[str]) -> bool:
    """Identify whether a non-zero ``claude`` exit looks like a
    subscription rate-limit / quota signal worth retrying on the
    fallback subscription.

    Match conditions:
    * stderr OR stdout matches ``_RATE_LIMIT_RE`` (explicit signal).
    * stderr is empty AND rc=1 (the host claude CLI's signature for
      a primary-subscription rate-limit; see hstack#512 KLLM repro).
    """
    if completed.returncode == 0:
        return False
    haystack = (completed.stderr or "") + "\n" + (completed.stdout or "")
    if _RATE_LIMIT_RE.search(haystack):
        return True
    if completed.returncode == 1 and (completed.stderr or "").strip() == "":
        return True
    return False


def _quota_failure_reason(completed: subprocess.CompletedProcess[str]) -> str:
    """Short string describing which signal triggered the fallback.

    Used by the ``relay-fallback-engaged`` log line so operators can
    distinguish explicit rate-limit messages from the empty-stderr
    rc=1 fingerprint when grepping telemetry.
    """
    haystack = (completed.stderr or "") + "\n" + (completed.stdout or "")
    if _RATE_LIMIT_RE.search(haystack):
        return "rate-limit"
    return "empty-stderr"


class _Reject(Exception):
    """A request the relay answers with ``status`` and ``{"error": error}``."""

    def __init__(self, status: int, error: str) -> None:
        super().__init__(error)
        self.status = status
        self.error = error


def _required_string(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or value == "":
        raise _Reject(400, f"missing or empty {key!r} (must be non-empty string)")
    return value


def _parse_request(body: bytes) -> tuple[str, str, float]:
    """Return ``(prompt, model, timeout)`` from a POST /complete body, or raise a 400."""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise _Reject(400, f"request body is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise _Reject(400, "request body must be a JSON object")
    prompt = _required_string(payload, "prompt")
    model = _required_string(payload, "model")
    timeout_raw = payload.get("timeout", 60.0)
    try:
        timeout = float(timeout_raw)
    except (TypeError, ValueError) as exc:
        raise _Reject(400, f"'timeout' must be a number, got {type(timeout_raw).__name__}") from exc
    if timeout <= 0 or timeout > 3600:
        raise _Reject(400, f"'timeout' must be in (0, 3600] seconds, got {timeout}")
    return prompt, model, timeout


def _invoke(
    cli_args: list[str], prompt: str, timeout: float, model: str, env_extra: dict[str, str] | None
) -> subprocess.CompletedProcess[str]:
    """Run the CLI once; a timeout is a 504 and a failed start a 500, both naming the attempt."""
    attempt = "" if env_extra is None else "fallback retry "
    try:
        return _run_claude(cli_args, prompt, timeout, env_extra=env_extra)
    except subprocess.TimeoutExpired as exc:
        raise _Reject(504, f"{_CLI_BINARY} {attempt}timed out after {timeout}s for model {model!r}") from exc
    except OSError as exc:
        raise _Reject(500, f"{_CLI_BINARY} {attempt}failed to start for model {model!r}: {exc}") from exc


def _with_fallback(
    primary: subprocess.CompletedProcess[str], cli_args: list[str], prompt: str, timeout: float, model: str
) -> tuple[subprocess.CompletedProcess[str], bool]:
    """Retry ONCE on the fallback subscription, and only on a quota signal (hstack#512).

    Empty stderr + rc=1 is the host claude CLI's signature for a rate-limited
    primary subscription. Transient/network failures must NOT silently consume
    the fallback subscription's quota, so anything else returns ``(primary, False)``.
    """
    fallback_token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN_FALLBACK")
    if primary.returncode == 0 or not fallback_token or not _looks_like_quota_failure(primary):
        return primary, False
    logger.warning(
        "relay-fallback-engaged model=%s reason=%s primary_rc=%d",
        model,
        _quota_failure_reason(primary),
        primary.returncode,
    )
    return _invoke(cli_args, prompt, timeout, model, {"CLAUDE_CODE_OAUTH_TOKEN": fallback_token}), True


def _content(
    completed: subprocess.CompletedProcess[str],
    primary: subprocess.CompletedProcess[str],
    fallback_engaged: bool,
    model: str,
) -> str:
    """The stripped stdout of a successful call; a failed or empty one is a 502."""
    if completed.returncode != 0:
        error_msg = (
            f"{_CLI_BINARY} exited with code {completed.returncode} for model {model!r}: {completed.stderr.strip()}"
        )
        if fallback_engaged:
            error_msg = (
                f"{error_msg} (primary subscription also failed: "
                f"rc={primary.returncode} stderr={primary.stderr.strip()!r})"
            )
        raise _Reject(502, error_msg)
    content = completed.stdout.strip()
    if content == "":
        raise _Reject(
            502, f"{_CLI_BINARY} returned empty response for model {model!r}; stderr: {completed.stderr.strip()}"
        )
    return content


def _complete(body: bytes) -> str:
    """Serve one POST /complete body end to end; every refusal is a :class:`_Reject`."""
    prompt, model, timeout = _parse_request(body)
    cli = shutil.which(_CLI_BINARY)
    if cli is None:
        raise _Reject(503, f"{_CLI_BINARY!r} not found in PATH")
    cli_args = [cli, "--print", "--output-format", "text", "--model", model, "--allowedTools", ""]
    primary = _invoke(cli_args, prompt, timeout, model, None)
    completed, fallback_engaged = _with_fallback(primary, cli_args, prompt, timeout, model)
    return _content(completed, primary, fallback_engaged, model)


class _RelayHandler(BaseHTTPRequestHandler):
    """Handle POST /complete and GET /healthz requests.

    All other paths and methods return 404. Request bodies over
    ``_MAX_BODY_BYTES`` are rejected with 413 so a pathological caller
    cannot OOM the relay.
    """

    def log_message(self, format: str, *args: Any) -> None:
        # Route the default stderr access log through ``logging`` so
        # operators running the relay under launchd see structured lines.
        logger.info("%s - - %s", self.address_string(), format % args)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._handle_healthz()
            return
        self._send_json(404, {"error": f"unknown path {self.path!r}"})

    def do_POST(self) -> None:
        if self.path != "/complete":
            self._send_json(404, {"error": f"unknown path {self.path!r}"})
            return
        self._handle_complete()

    def _handle_healthz(self) -> None:
        cli = shutil.which(_CLI_BINARY)
        if cli is None:
            self._send_json(503, {"ok": False, "error": f"{_CLI_BINARY!r} not found in PATH"})
            return
        self._send_json(200, {"ok": True, "cli_path": cli})

    def _handle_complete(self) -> None:
        body = self._read_body()
        if body is None:
            return  # _read_body already sent an error response
        try:
            content = _complete(body)
        except _Reject as reject:
            self._send_json(reject.status, {"error": reject.error})
            return
        self._send_json(200, {"content": content})

    def _read_body(self) -> bytes | None:
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            self._send_json(411, {"error": "missing Content-Length header"})
            return None
        try:
            length = int(length_header)
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length header"})
            return None
        if length < 0 or length > _MAX_BODY_BYTES:
            self._send_json(413, {"error": f"request body size {length} exceeds limit {_MAX_BODY_BYTES}"})
            return None
        return self.rfile.read(length)

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def _build_server(host: str, port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), _RelayHandler)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Host-side HTTP relay for the claude CLI — lets a Linux "
            "container invoke the host's claude-code subscription "
            "without Keychain access issues on macOS."
        )
    )
    parser.add_argument(
        "--host",
        default=_DEFAULT_HOST,
        help=(
            f"bind address (default {_DEFAULT_HOST}; keep this on "
            "loopback unless you know what you're doing)"
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_DEFAULT_PORT,
        help=f"bind port (default {_DEFAULT_PORT})",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    logging.basicConfig(
        level=args.log_level,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )
    if shutil.which(_CLI_BINARY) is None:
        logger.error(
            "%s CLI not found in PATH; relay cannot serve completions",
            _CLI_BINARY,
        )
        # Keep running — /healthz will surface the problem. Operators may
        # start the relay before installing the CLI.
    server = _build_server(args.host, args.port)
    logger.info(
        "claude-cli-relay listening on http://%s:%d (cli=%s)",
        args.host,
        args.port,
        shutil.which(_CLI_BINARY) or "<missing>",
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("received SIGINT, shutting down")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
