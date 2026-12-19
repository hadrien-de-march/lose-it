"""Claiming a fragment by RENAME, and putting it back if it does not match.

Split out of ``_ci_audit_journal`` when that file crossed the 400-line budget
(agent-review on #1604), the fourth split this tool has needed. These are the
filesystem primitives the recovery is built from -- claim, compare, settle,
restore -- and they reference nothing but each other, which is what makes them
a module rather than a slice.

NOT a public API: the only supported call site is ``ci_audit_fragments.py``.
"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
from pathlib import Path
from typing import NoReturn

# The infix that marks a private claim. Lives here, with the
# only code that writes or reads one.
_CLAIM_INFIX = ".folding-"


def _leftover_claims(candidate: Path) -> list[Path]:
    """Private names an interrupted consume of ``candidate`` may have left."""
    prefix = f".{candidate.name}{_CLAIM_INFIX}"
    return sorted(p for p in candidate.parent.iterdir() if p.name.startswith(prefix))


def _claim(path: Path) -> Path | None:
    """Move the file at ``path`` to a fresh private name beside it, atomically.

    The private name is created FIRST (``mkstemp``: unique, owned by this
    process), so the rename can replace nothing but that placeholder -- a
    fixed ``.<name>.folding-<pid>`` would clobber a leftover of the same name
    the moment a pid is reused. ``None`` when nothing is at ``path`` any more.
    """
    try:
        fd, private = tempfile.mkstemp(prefix=f".{path.name}{_CLAIM_INFIX}", dir=path.parent)
    except OSError as exc:
        _refuse_unconsumed(path, exc)
    os.close(fd)
    try:
        os.rename(path, private)
    except OSError as exc:
        os.unlink(private)
        if isinstance(exc, FileNotFoundError):
            return None
        _refuse_unconsumed(path, exc)
    return Path(private)


def _settle(private: Path, original: Path, expected: str) -> bool:
    """Delete the claimed file if its bytes were folded; otherwise give it back.

    Both branches act on ``private``, a name nothing else writes, which is
    what makes the read and the delete answer the same question.
    """
    try:
        digest = hashlib.sha256(private.read_bytes()).hexdigest()
    except OSError as exc:
        _refuse_unconsumed(private, exc)
    if digest != expected:
        _restore(private, original)
        return False
    try:
        private.unlink()
    except OSError as exc:
        _refuse_unconsumed(private, exc)
    return True


def _restore(private: Path, original: Path) -> None:
    """Put a claimed file whose bytes were NOT the folded ones back under its name.

    ``link`` then ``unlink``, not a rename back: a rename REPLACES whatever now
    sits at the original name, and a file that appeared there since the claim
    is precisely the replacement this shape exists to leave alone. A hard link
    refuses an existing destination, so the newer file survives and the
    claimed body stays at its private name -- both named on stderr, nothing
    deleted. ``follow_symlinks=False`` so a symlinked fragment goes back as
    the symlink it was, not as a hard link to its target.
    """
    try:
        os.link(private, original, follow_symlinks=False)
    except OSError as exc:
        print(
            f"ci_audit_fragments: {original.name} changed since it was folded, and "
            f"could not be put back under its own name ({exc.strerror}); its content "
            f"is kept at {private}. Reconcile it by hand with whatever now sits at "
            f"{original.name}, then re-run --collect.",
            file=sys.stderr,
        )
        return
    private.unlink()
    print(
        f"ci_audit_fragments: {original.name} changed since it was folded; "
        "leaving it in place so the edit is not lost. Re-run --collect to "
        "fold the new content.",
        file=sys.stderr,
    )


def _refuse_unconsumed(path: Path, exc: OSError) -> NoReturn:
    """A folded fragment that cannot be deleted must not read as a clean collect.

    The body is already in the audit by this point; naming the exact file
    turns a silent double-fold into a fixable error.
    """
    raise SystemExit(
        "ci_audit_fragments: the audit document WAS updated, but these "
        "already-folded fragments could not be deleted. Remove them by hand, "
        f"or the next --collect duplicates their content:\n  {path}: {exc}"
    ) from exc
