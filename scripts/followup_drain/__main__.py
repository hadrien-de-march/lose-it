"""``python3 scripts/followup_drain <verb>``, or ``PYTHONPATH=scripts python3 -m followup_drain <verb>``."""

from __future__ import annotations

import sys
from pathlib import Path

if not __package__:  # run as a directory: put scripts/ on the path in place of this package's own folder
    sys.path[0] = str(Path(__file__).absolute().parents[1])

from followup_drain.cli import main

if __name__ == "__main__":
    sys.exit(main())
