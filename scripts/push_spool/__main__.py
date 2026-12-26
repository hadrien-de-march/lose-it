"""``python3 scripts/push_spool <verb>``, or ``PYTHONPATH=scripts python3 -m push_spool <verb>``."""

from __future__ import annotations

import sys
from pathlib import Path

if not __package__:  # run as a directory: put scripts/ on the path in place of this package's own folder
    sys.path[0] = str(Path(__file__).absolute().parents[1])
#: Where scripts/push_spool is a link, some scripts it imports are only beside the linked package: looked in last.
_BESIDE = str(Path(__file__).resolve().parents[1])
if _BESIDE not in sys.path:
    sys.path.append(_BESIDE)

from push_spool.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
