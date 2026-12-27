"""The rendered ``gate_starvation`` entry of ``config.json`` (``check_platform.gate_starvation``).

``hstack sync`` validated each field when it wrote the file (``hstack.check_platform_gate_starvation``), so a missing
or malformed one is a defect of the file. An absent key (a render older than this knob) is none, and so is a block
without a gate kind for the two starvation rows: both are NA.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

#: A scaler kind name and a room member name; the same pattern the policy reader checks.
_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")


@dataclass(frozen=True)
class GateStarvation:
    """Where the scaler logs its ticks, which of its kinds gate a PR, and who is told of an episode."""

    scaler_log: str
    gate_kinds: tuple[str, ...]
    notify_member: str | None = None


def read_gate_starvation(payload: dict[str, object], path: Path, error: type[Exception]) -> GateStarvation | None:
    """``gate_starvation``: an object with ``scaler_log`` and ``gate_kinds``, which may be empty when nobody is to be
    told; absent is none; a defect raises."""
    raw = payload.get("gate_starvation")
    if raw is None:
        return None
    log = raw.get("scaler_log") if isinstance(raw, dict) else None
    kinds = raw.get("gate_kinds") if isinstance(raw, dict) else None
    member = raw.get("notify_member") if isinstance(raw, dict) else None
    if not (isinstance(log, str) and log and isinstance(kinds, list) and (kinds or member is None)
            and all(isinstance(k, str) and _NAME_RE.fullmatch(k) for k in kinds)
            and (member is None or (isinstance(member, str) and _NAME_RE.fullmatch(member)))):
        raise error(f"{path}: 'gate_starvation' needs a 'scaler_log' path, a 'gate_kinds' list of kind names and, "
                    f"beside at least one kind, an optional 'notify_member' matching {_NAME_RE.pattern!r}; "
                    f"got {raw!r}. Re-run `hstack sync`.")
    return GateStarvation(log, tuple(str(k) for k in kinds), member)
