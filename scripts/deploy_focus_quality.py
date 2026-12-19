#!/usr/bin/env python3
"""Deploy proof reads the base fast_platform rule; timed windows are retired.

Rule readers and the proof ledger remain active. The CLI reports ``status`` and
refuses every other command (exit 2)."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from deploy_evidence_config import EvidenceConfig  # noqa: E402 — sys.path bootstrap must precede the sibling import

#: ``status`` exit code when the rule could not be READ: never 0, so no caller
#: mistakes "unknown" for a real INACTIVE.
STATUS_UNREADABLE_EXIT = 3
LEDGER_NAME = "deploy-focus-quality-waivers.jsonl"


@dataclass(frozen=True)
class WindowReading:
    """The fast-platform rule as the deploy evidence reads it.

    ``unreadable`` marks an INACTIVE reading whose cause is that the rule could
    not be READ: it gates like any INACTIVE reading, but ``status`` exits 3 on it.
    """

    reason: str
    fast_platform: bool
    unreadable: bool = False

    @property
    def active(self) -> bool:
        return self.fast_platform


def read_window(config: EvidenceConfig, now: datetime) -> WindowReading:
    return WindowReading(f"fast platform rule {'ON' if config.fast_platform else 'OFF'} (base .hstack.yaml)",
                         fast_platform=config.fast_platform)


def read_waiver_window(config: EvidenceConfig, now: datetime) -> WindowReading:
    return read_window(config, now)


def ledger_path(config: EvidenceConfig) -> Path:
    return config.state_path / LEDGER_NAME


def record_waiver(config: EvidenceConfig, entry: dict[str, object]) -> Path:
    """Append one row to the waiver ledger; a write failure raises (never silent)."""

    path = ledger_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return path


def main(argv: list[str] | None = None, *, config: EvidenceConfig | None = None) -> int:
    from fast_platform_rule import retired, status

    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments not in (["status"], ["--status"]):
        return retired()
    return status()


if __name__ == "__main__":
    raise SystemExit(main())
