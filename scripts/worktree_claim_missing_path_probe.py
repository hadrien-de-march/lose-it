"""Tell whether a path is missing without ambiguity.

usage: worktree_claim_missing_path_probe.py PATH

Exit 0: PATH does not exist (lstat raised FileNotFoundError). Exit 1: it exists. Exit 2: lstat failed for
another reason, which is printed on stdout.

The probe of ``_path_is_missing_without_ambiguity`` in ``worktree-claim-classify.sh``. It used to run there as a
heredoc and moved to this file, unchanged, for the size cap (#1489).
"""

import os
import sys

path = sys.argv[1]
try:
    os.lstat(path)
except FileNotFoundError:
    raise SystemExit(0)
except PermissionError as exc:
    print(f"{type(exc).__name__}: {exc.strerror or str(exc) or 'permission denied'}")
    raise SystemExit(2)
except OSError as exc:
    print(f"{type(exc).__name__}: {exc.strerror or str(exc) or 'os error'}")
    raise SystemExit(2)
else:
    raise SystemExit(1)
