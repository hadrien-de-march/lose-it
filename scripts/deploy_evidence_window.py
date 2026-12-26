"""The rule state of the gate's record: the fast-platform rule as ``deploy_focus_quality`` reads it, or UNKNOWN."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_config import EvidenceConfig  # noqa: E402


def window_block(config: EvidenceConfig, now: datetime) -> dict[str, object]:
    try:
        import deploy_focus_quality

        reading = deploy_focus_quality.read_waiver_window(config, now)
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        return _unreadable_window(f"{type(exc).__name__}: {exc}")
    if reading.unreadable:
        return _unreadable_window(reading.reason)
    return {"active": reading.active, "reason": reading.reason, "unreadable": False}


def _unreadable_window(cause: str) -> dict[str, object]:
    """An unreadable window is evidence the check could not gather: named on stderr, and UNKNOWN overall."""

    print(f"deploy-evidence-gate: the deploy-focus-quality window is UNREADABLE ({cause}); the verdict is UNKNOWN",
          file=sys.stderr)
    return {"active": None, "reason": f"unreadable: {cause}", "unreadable": True}
