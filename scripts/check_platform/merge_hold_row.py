"""Row ``merge_hold``: the live hold on this repository's merges (``scripts/merge_hold.py``), only while there is one.

WARN, so a hold is seen and never turns the board red: somebody set it on purpose and it ends by itself. The record is
parsed by the module the merge paths read it with. A checkout without that module (its ``scripts`` group is off) has no
hold to show. A listing that cannot be read, or an offline board that holds none, is an unknown row, never "no hold".

Reads: one REST page, cached :data:`~check_platform.context.TTL_LIVE_SECONDS`.
"""

from __future__ import annotations

import importlib
import json
from typing import Final

from check_platform.context import Context, as_list
from check_platform.rows import Row, Status

ROW: Final = "merge_hold"
SECTION: Final = "merge_flow"
TARGET: Final = "no merge hold outside a release"
MODULE: Final = "merge_hold_state"
JQ: Final = "[.[]|{number,created_at,body}+(if .pull_request then {pull_request:1} else {} end)]"


def build(ctx: Context) -> list[Row]:
    """One row naming every live hold, strictest first; no row without one."""
    try:
        state = importlib.import_module(MODULE)
    except ModuleNotFoundError:
        return []
    listed = as_list(ctx.gh.json(state.endpoint(ctx.repo), jq=JQ), "merge hold listing")
    holds = state.live(state.every_hold(json.dumps(listed)), ctx.now)
    if not holds:
        return []
    return [Row(ROW, SECTION, Status.WARN, "; ".join(hold.text() for hold in holds), TARGET, (),
                f"nothing to repair: wait until {state.paris(holds[0].ends_at)}, or ask {holds[0].owner} to run "
                "`python3 scripts/merge_hold.py end`")]
