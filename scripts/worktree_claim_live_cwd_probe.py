"""Scan a /proc-shaped tree for a live process whose cwd or an open file is inside a worktree.

usage: worktree_claim_live_cwd_probe.py WORKTREE PROC_ROOT

Exit 0: a live process uses the worktree. Exit 3: none does (a complete negative scan). Exit 2: the scan is
incomplete (an entry of a live process stayed unreadable, or PROC_ROOT cannot be listed). A negative answer
uses a reserved code because Python startup/runtime failures commonly exit 1 and must never masquerade as a
successful negative scan.

The /proc fallback of ``_has_live_cwd_in_worktree`` in ``worktree-claim-classify.sh``. It used to run there as
a heredoc and moved to this file, unchanged, for the size cap (#1489).
"""

import os
import sys
import time

# A process that is exiting or exec-ing answers EACCES/EPERM for its cwd and
# fd entries while it is torn down (its credentials/dumpable state change under
# the reader), then vanishes or becomes a zombie that holds nothing. Reading
# that transient as "incomplete" made a busy host (many short-lived processes)
# refuse an operator's `release --force` with LIVE_CWD_UNKNOWN even though no
# live process was in the worktree. So an unreadable entry is retried, and is
# only INCOMPLETE if the process is still alive and still unreadable after the
# retries: a persistent EACCES on a live process stays fail-closed.
SETTLE_ATTEMPTS = 5
SETTLE_DELAY_SECONDS = 0.05


def holds_nothing(proc_root, name):
    """True when the process is gone, dying (X) or a zombie (Z)."""
    try:
        with open(f"{proc_root}/{name}/stat", encoding="utf-8", errors="replace") as handle:
            raw = handle.read()
    except (FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return False
    state = raw.rpartition(")")[2].split()[:1]
    return state in (["Z"], ["X"], ["x"])


def settled(proc_root, name, operation, path):
    """Run `operation(path)`; retry transient errors of a dying process.

    Raises ProcessLookupError when the process holds nothing any more (the
    caller skips it) and the last OSError when a live process stays unreadable.
    """
    last_error = None
    for attempt in range(SETTLE_ATTEMPTS):
        try:
            return operation(path)
        except (FileNotFoundError, ProcessLookupError):
            raise
        except OSError as exc:
            last_error = exc
            if holds_nothing(proc_root, name):
                raise ProcessLookupError(name) from exc
            if attempt + 1 < SETTLE_ATTEMPTS:
                time.sleep(SETTLE_DELAY_SECONDS)
    raise last_error


def inside(path, target):
    return path == target or path.startswith(target + os.sep)


def cwd_status(proc_root, name, target):
    """``live`` when the process's cwd is in the worktree, ``skip`` when it vanished, else ``clear``/``incomplete``."""
    cwd_link = f"{proc_root}/{name}/cwd"
    try:
        cwd = os.path.realpath(settled(proc_root, name, os.readlink, cwd_link))
    except (FileNotFoundError, ProcessLookupError):
        return "skip"
    except OSError as exc:
        print(f"worktree-claim: cannot inspect {cwd_link}: {exc}", file=sys.stderr)
        return "incomplete"
    return "live" if inside(cwd, target) else "clear"


def fd_status(proc_root, name, target):
    """``live`` when an open file of the process is in the worktree, else ``clear`` or ``incomplete``."""
    fd_dir = f"{proc_root}/{name}/fd"
    incomplete = False
    try:
        fds = settled(proc_root, name, os.listdir, fd_dir)
    except (FileNotFoundError, ProcessLookupError):
        fds = []
    except OSError as exc:
        print(f"worktree-claim: cannot inspect {fd_dir}: {exc}", file=sys.stderr)
        incomplete = True
        fds = []
    for fd in fds:
        try:
            link = settled(proc_root, name, os.readlink, f"{fd_dir}/{fd}")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as exc:
            print(f"worktree-claim: cannot inspect {fd_dir}/{fd}: {exc}", file=sys.stderr)
            incomplete = True
            continue
        # Pipes, sockets and anon inodes read as ``pipe:[N]``; only paths count.
        held = os.path.realpath(link) if link.startswith("/") else ""
        if inside(held, target):
            return "live"
    return "incomplete" if incomplete else "clear"


def main(argv):
    target = os.path.realpath(argv[1])
    proc_root = os.path.realpath(argv[2])
    try:
        processes = os.listdir(proc_root)
    except OSError as exc:
        print(f"worktree-claim: cannot enumerate {proc_root}: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    incomplete = False
    for name in processes:
        if not name.isdigit():
            continue
        cwd = cwd_status(proc_root, name, target)
        if cwd == "live":
            return 0
        if cwd == "incomplete":
            incomplete = True
        if cwd != "clear":
            continue
        fds = fd_status(proc_root, name, target)
        if fds == "live":
            return 0
        incomplete = incomplete or fds == "incomplete"
    return 2 if incomplete else 3


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
