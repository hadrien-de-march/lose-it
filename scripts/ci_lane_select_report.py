#!/usr/bin/env python3
"""What the lane-selection engine publishes: ``$GITHUB_OUTPUT`` lines and a log.

The OUTPUT CONTRACT (read by the rendered ``select-lanes`` step and by any
consumer-local workflow job that calls the engine directly):

* ``lane_<lane>_needed=true|false`` — one line per declared lane, in declaration order.
* ``any_lane_needed=true|false`` — whether at least one lane runs. The canonical
  workflow's single test job (``quality``) reads this until per-lane jobs exist.
* ``lanes_needed=<json>`` — the same answer as one JSON object
  (``{"<lane>": true, ...}``), for ``fromJSON(...)['<lane>']`` in an ``if:``.
* ``lane_<lane>_matrix=[1,...,N]`` — ONLY for a lane declaring ``shard_count`` N > 1:
  the shard indices a ``strategy.matrix`` over that lane iterates, each shard
  taking its files from ``scripts/ci_unit_shard_files.py --shard i --total N``.
  A one-shard lane publishes no matrix (QTP port Prompt 3).
* ``lane_<lane>_tests=<space-separated test paths>|FULL_SHARDS`` — ONLY for a lane
  declaring ``impact: true``: the reverse-import closure of its changed Python
  files (``scripts/ci_test_impact.py``), or ``FULL_SHARDS`` whenever that cannot
  be proven sound (a gate file, a full run, a non-Python change, no reaching
  test). Empty for an unselected lane (QTP port Prompt 6).

EVERY PER-LANE KEY STARTS WITH :data:`LANE_KEY_PREFIX`. A lane name is chosen by
the consumer, and a bare ``<lane>_needed`` shares one namespace with the fixed
keys: a lane named ``any_lane`` would print ``any_lane_needed`` twice, one named
``lanes`` would shadow ``lanes_needed``, and one named ``quality`` or
``shellcheck`` would collide with the keys the rendered step writes itself.
``lane_<name>_...`` can equal none of them, whatever the name, so the class is
closed by construction rather than by a list of reserved names.

Every changed path the log prints goes through ``main_ci_policy.printable`` so a
filename with a newline cannot forge a second output or log line.

Guard test: tests/test_ci_lane_select.py
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from ci_lane_select_rules import LaneDecision  # noqa: E402
from main_ci_policy import printable  # noqa: E402


#: The namespace every per-lane output key lives in (see the module docstring).
LANE_KEY_PREFIX = "lane_"


def _flag(value: bool) -> str:
    return "true" if value else "false"


def _matrix_line(decision: LaneDecision) -> str:
    shards = list(range(1, decision.lane.shard_count + 1))
    return f"{LANE_KEY_PREFIX}{decision.lane.name}_matrix={json.dumps(shards, separators=(',', ':'))}"


def github_output(decisions: Sequence[LaneDecision], tests: Mapping[str, str] | None = None) -> str:
    """The ``$GITHUB_OUTPUT`` lines for ``decisions``; ``tests`` maps an impact lane to its answer."""

    lines = [f"{LANE_KEY_PREFIX}{decision.lane.name}_needed={_flag(decision.selected)}" for decision in decisions]
    lines.extend(_matrix_line(decision) for decision in decisions if decision.lane.shard_count > 1)
    lines.extend(f"{LANE_KEY_PREFIX}{name}_tests={answer}" for name, answer in (tests or {}).items())
    lines.append(f"any_lane_needed={_flag(any(decision.selected for decision in decisions))}")
    needed = {decision.lane.name: decision.selected for decision in decisions}
    lines.append(f"lanes_needed={json.dumps(needed, separators=(',', ':'))}")
    return "".join(f"{line}\n" for line in lines)


def human_log(decisions: Sequence[LaneDecision], changed: Sequence[str]) -> str:
    """The step log: every changed path, then each lane's verdict and why."""

    lines = [f"ci-lane-select: {len(changed)} changed path(s)"]
    lines.extend(f"  {printable(path)}" for path in changed)
    for decision in decisions:
        verdict = "RUN " if decision.selected else "skip"
        lines.append(f"ci-lane-select: {verdict} {decision.lane.name} -- {printable(decision.why)}")
    selected = [decision.lane.name for decision in decisions if decision.selected]
    lines.append(f"ci-lane-select: selected {len(selected)}/{len(decisions)}: {', '.join(selected) or '(none)'}")
    return "\n".join(lines) + "\n"
