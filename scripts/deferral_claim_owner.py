#!/usr/bin/env python3
"""Who OWNS a deferral pickup claim, and is that owner still there? (hstack#6745)

Loaded by path beside ``deferral_claim`` (like ``deferral_claim_expiry``), which
injects ``ClaimStoreError``, ``process_start`` and ``usable_timestamp`` so the
three files share one exception class.

**The incident.** The documented filing call passed ``--owner-pid "$$"``. Under
an agent's shell tool every command runs in a fresh ``zsh -c``, so ``$$`` is a
shell that exits with the command, not the agent. A claim taken that way
recorded pid 4242, a system daemon alive for days, and read OWNED for as long
as that daemon lived: a follow-up could not seal its tracker until the claim
file was moved aside by hand.

Two answers, both here:

1. **An owner pid must be this claimant or one of its ancestors.** A process
   that does not contain the claimant cannot be the session that holds the
   claim. The ancestry walk is the robust test: a start-time comparison would
   refuse every legitimate long-lived shell (it necessarily started before the
   command it runs) and would accept any unrelated process started a moment
   later.
2. **An owner token plus a heartbeat.** ``--owner-token`` (default: the agent
   session id from the environment) names the owner; the claim records a
   heartbeat TTL and the owner refreshes ``<claim>.heartbeat``. The claim is
   live while its newest beat (the claim time counts as the first) is younger
   than that TTL, and FREE after it, whatever process happens to hold a pid.
   The claim stores only the token's SHA-256 (``owner_token_sha256``), and no
   message prints the token: it is the credential a heartbeat is proven by.
   A claim without that field (every claim written before this) keeps the
   pid and TTL rules of ``deferral_claim_expiry`` unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

#: Heartbeat TTL when the base ``.hstack.yaml`` sets none (hstack#6745: 30 min).
DEFAULT_HEARTBEAT_TTL_S = 30 * 60
#: ``review.<TTL_KNOB>`` in the BASE ``.hstack.yaml``, in minutes.
TTL_KNOB = "deferral_claim_heartbeat_ttl_minutes"
TTL_MINUTES_MIN, TTL_MINUTES_MAX = 1, 24 * 60
#: Where the default owner token comes from, first non-empty wins.
OWNER_TOKEN_ENVS = ("HSTACK_DEFERRAL_OWNER_TOKEN", "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID", "CODEX_THREAD_ID")
_TOKEN_MAX_CHARS = 200
# A beat stamped further ahead than this is a wrong clock, not a live owner:
# counting it would keep the claim OWNED until that future moment.
_FUTURE_SKEW_S = 60.0
_ANCESTRY_MAX_DEPTH = 64
#: The claim field holding the owner token's digest; its presence makes a token claim.
OWNER_DIGEST_FIELD = "owner_token_sha256"

# Injected by ``deferral_claim`` immediately after loading this module.
ClaimStoreError: Any = None
process_start: Any = None
usable_timestamp: Any = None


def parent_pid(pid: int, run: Callable[..., Any] = subprocess.run) -> int | None:
    """``pid``'s parent, or None when ``/bin/ps`` no longer lists it; any other ``ps`` answer refuses."""
    if pid == os.getpid():
        return os.getppid()
    try:
        result = run(
            ["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ClaimStoreError(f"could not read the parent of pid {pid} with /bin/ps: {exc}") from exc
    text, complaint = result.stdout.strip(), result.stderr.strip()
    if result.returncode == 1 and not text and not complaint:
        return None  # ps lists no such process: the chain ends here
    if result.returncode != 0 or not text.isdigit():
        # Not "unrelated": the relationship could not be read, so say why.
        raise ClaimStoreError(
            f"could not determine the parent of pid {pid}: /bin/ps exited {result.returncode}, expected a "
            f"numeric PPID, got {text!r}, stderr {complaint!r}"
        )
    return int(text)


def is_ancestor_or_self(owner_pid: int) -> bool:
    """Whether ``owner_pid`` is this process or one of the processes above it."""
    current: int | None = os.getpid()
    for _ in range(_ANCESTRY_MAX_DEPTH):
        if current is None or current <= 0:
            return False
        if current == owner_pid:
            return True
        if current == 1:
            return False
        current = parent_pid(current)
    return False


def require_owner_is_ancestor(owner_pid: int) -> None:
    """Refuse an owner pid that cannot be the session holding this claim, naming both start times."""
    if is_ancestor_or_self(owner_pid):
        return
    me = os.getpid()
    raise ClaimStoreError(
        f"owner_pid {owner_pid} (started {process_start(owner_pid) or 'at an unreadable time'}) is neither this "
        f"claimant (pid {me}, started {process_start(me) or 'at an unreadable time'}) nor one of its ancestors, "
        "so it cannot be the session that holds this claim: a claim recording it would read OWNED for as long "
        "as that unrelated process lives (hstack#6745). Pass --owner-token (an agent session id is the default) "
        "and refresh it with --heartbeat, or the pid of the long-lived shell that runs this command."
    )


def owner_token_from_env(environ: Mapping[str, str]) -> str:
    """The first non-empty of :data:`OWNER_TOKEN_ENVS`, or ``""``."""
    for name in OWNER_TOKEN_ENVS:
        value = environ.get(name, "").strip()
        if value:
            return value
    return ""


def owner_digest(token: str) -> str:
    """The SHA-256 a claim records in place of the owner token itself."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_owner_token(token: str) -> str:
    """``token`` when it is a usable owner identity, else refuse with its length only: the token is a credential."""
    if not token or len(token) > _TOKEN_MAX_CHARS or not token.isprintable() or any(c.isspace() for c in token):
        raise ClaimStoreError(
            f"owner token must be 1..{_TOKEN_MAX_CHARS} printable characters without whitespace; got {len(token)} "
            "characters (the value is not shown: it is the credential a heartbeat is proven by)"
        )
    return token


def validate_heartbeat_ttl(seconds: object, source: str) -> int:
    """A heartbeat TTL in seconds, bounded like the knob; refuse anything else."""
    low, high = TTL_MINUTES_MIN * 60, TTL_MINUTES_MAX * 60
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not low <= seconds <= high:
        raise ClaimStoreError(
            f"{source}: owner_heartbeat_ttl_s must be an integer of seconds in {low}..{high}; got {seconds!r}. "
            "The claim stands until an operator inspects it: inspect the file, then delete it if its owner is gone."
        )
    return seconds


def heartbeat_ttl_from_config(config_text: str, source: str) -> int:
    """``review.deferral_claim_heartbeat_ttl_minutes`` of ``config_text`` in seconds (default 30 min)."""
    if not config_text.strip():
        return DEFAULT_HEARTBEAT_TTL_S
    import yaml  # noqa: PLC0415 -- only a token claim reads the config

    try:
        raw = yaml.safe_load(config_text)
    except yaml.YAMLError as exc:
        raise ClaimStoreError(f"{source}: unparseable YAML: {exc}") from exc
    if raw is None:
        return DEFAULT_HEARTBEAT_TTL_S
    if not isinstance(raw, dict):
        raise ClaimStoreError(f"{source}: expected a YAML mapping, got {type(raw).__name__}")
    review = raw.get("review")
    if review is None:
        return DEFAULT_HEARTBEAT_TTL_S
    if not isinstance(review, dict):
        raise ClaimStoreError(f"{source}: `review` must be a mapping, got {type(review).__name__}")
    if TTL_KNOB not in review:
        return DEFAULT_HEARTBEAT_TTL_S
    return _ttl_minutes_to_seconds(review[TTL_KNOB], source)


def _ttl_minutes_to_seconds(value: object, source: str) -> int:
    """The knob's minutes as seconds, or refuse naming the value."""
    if isinstance(value, bool) or not isinstance(value, int) or not TTL_MINUTES_MIN <= value <= TTL_MINUTES_MAX:
        raise ClaimStoreError(
            f"{source}: review.{TTL_KNOB} must be a YAML integer of minutes in "
            f"{TTL_MINUTES_MIN}..{TTL_MINUTES_MAX}; got {value!r}"
        )
    return value * 60


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def read_base_heartbeat_ttl(base_ref: str = "main", run: Runner = subprocess.run) -> int:
    """The heartbeat TTL from ``origin/<base_ref>:.hstack.yaml``: the BASE, never the working tree."""
    source = f"origin/{base_ref}:.hstack.yaml"
    try:
        result = run(["git", "show", source], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ClaimStoreError(f"could not read {source} for review.{TTL_KNOB}: {exc}") from exc
    if result.returncode != 0:
        complaint = result.stderr.strip()
        if "does not exist in" in complaint or "exists on disk, but not in" in complaint:
            return DEFAULT_HEARTBEAT_TTL_S  # the base carries no config: the default
        raise ClaimStoreError(
            f"could not read {source} for review.{TTL_KNOB}: git show exited {result.returncode}: {complaint}"
        )
    return heartbeat_ttl_from_config(result.stdout, source)


def heartbeat_path(claim: Path) -> Path:
    """The owner's heartbeat file beside ``claim``."""
    return claim.with_suffix(".heartbeat")


def write_heartbeat(claim: Path, claim_token: str) -> float:
    """Stamp a beat for the claim carrying ``claim_token``, atomically; returns its time."""
    now = time.time()
    target = heartbeat_path(claim)
    try:
        fd, staging = tempfile.mkstemp(dir=claim.parent, prefix=".heartbeat-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps({"token": claim_token, "at": now}))
            os.replace(staging, target)
        finally:
            Path(staging).unlink(missing_ok=True)
    except OSError as exc:
        raise ClaimStoreError(f"could not write heartbeat {target}: {exc}") from exc
    return now


def _beat_at(claim: Path, claim_token: object) -> float | None:
    """The newest beat for THIS claim; a previous holder's beat (another token) is not one."""
    path = heartbeat_path(claim)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ClaimStoreError(f"could not read heartbeat {path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        print(f"deferral-claim: heartbeat {path} is not a JSON object; ignoring it", file=sys.stderr)
        return None
    if data.get("token") != claim_token:
        return None
    return usable_timestamp(data.get("at"))


def heartbeat_expired(claim: Path, holder: Mapping[str, object]) -> bool:
    """Whether a token claim's newest beat (the claim time counts) is older than its recorded TTL."""
    ttl = validate_heartbeat_ttl(holder.get("owner_heartbeat_ttl_s"), f"claim {claim}")
    now = time.time()
    beats = {"claimed_at": usable_timestamp(holder.get("claimed_at")),
             "heartbeat": _beat_at(claim, holder.get("token"))}
    credible: list[float] = []
    for name, beat in beats.items():
        if beat is not None and beat > now + _FUTURE_SKEW_S:
            print(f"deferral-claim: ignoring the {name} time of claim {claim}: {beat:.0f} is {beat - now:.0f} s ahead "
                  f"of this host's clock ({now:.0f}), past the {_FUTURE_SKEW_S:.0f} s skew allowed", file=sys.stderr)
        elif beat is not None:
            credible.append(beat)
    if not credible:
        return True
    return now - max(credible) > ttl
