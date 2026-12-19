"""What must be TRUE before a collect touches anything.

Split out of ``_ci_audit_collect`` when that file crossed the 400-line
budget, the same way ``_ci_audit_folding`` and ``_ci_audit_body_shape``
were split before it (review of hstack#1604). Everything here refuses or
reports; nothing here mutates. ``_ci_audit_collect`` re-exports the names
so no call site has to know there is another file.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _require_fragments_dir(fragments_dir: Path) -> None:
    """Refuse a collect with no fragments directory to read."""

    _reject_non_directory(fragments_dir)
    if not fragments_dir.is_dir():
        raise SystemExit(
            f"ci_audit_fragments: fragments directory not found at {fragments_dir}; "
            "nothing to collect."
        )

def _require_audit_document(audit_path: Path) -> None:
    """Refuse a collect with nothing to fold the fragments INTO.

    Checked on EVERY collect, including one that finds no fragments. Deferring
    it until fragments existed made a missing document indistinguishable from
    an empty queue, which is the one case where the operator most needs to be
    told (review of hstack#1604).
    """

    if audit_path.is_symlink():
        raise SystemExit(
            f"ci_audit_fragments: {audit_path} is a symlink, so it is refused rather than "
            "followed. A collect REPLACES the document by rename and writes its lock and "
            "journal beside it, so following a link would rewrite a file in a directory "
            "nobody named on the command line. Point --audit at the document itself."
        )
    if not audit_path.is_file():
        raise SystemExit(
            f"ci_audit_fragments: audit document not found at {audit_path}; create it "
            "from the skeleton in the accelerate-ci skill before collecting."
        )

def _refuse_or_pass_unreadable_git_status(audit_path: Path, stderr: str) -> None:
    """A git that said NOT-A-REPOSITORY answered; any other failure did NOT.

    Collapsing every nonzero exit into "no claim" was the ambiguity a review
    flagged: it read a permission failure or a corrupt object store as though
    git had cheerfully reported "this file is not tracked here", which is the
    one reading that lets the fold proceed. Those are different facts, and the
    difference decides whether the document can be restored afterwards.

    So the benign exit is recognised by what git SAYS, and everything else
    refuses while naming the stderr -- the same rule this codebase applies to
    a check that could not run: it is no evidence of absence.
    """

    text = stderr.strip()
    if "not a git repository" in text.lower():
        return
    # "dubious ownership" deliberately does NOT pass here: that is git REFUSING
    # to answer, not git reporting an untracked file. The document may well be
    # tracked and dirty behind that refusal.
    detail = text or "git exited nonzero with no message"
    raise SystemExit(
        f"ci_audit_fragments: could not read the git status of {audit_path}, so whether a "
        f"collect would overwrite an uncommitted edit is UNKNOWN: {detail}. A collect "
        "replaces the document, so this refuses rather than treating an unrun check as a "
        "clean tree. Fix the repository, or pass --audit a path outside it."
    )


def _require_audit_recoverable(audit_path: Path) -> None:
    """Refuse a collect that would overwrite an UNCOMMITTED edit to the audit.

    A fold replaces the audit wholesale by rename, and the window between the
    last verification and that rename cannot be closed here: the kernel offers
    no compare-and-swap on rename, an external editor never takes the collect
    lock, and holding the file open does not help because an atomic save
    replaces the INODE. Three rounds narrowed that window; a fourth would
    narrow it again and leave the same finding.

    So this closes the REALISTIC case instead of the general race -- a human
    part-way through editing the audit -- by refusing while git reports the
    document dirty, when the edit is exactly what no commit could restore.

    Three outcomes, not two, because "git cannot answer" was hiding two very
    different facts (agent-review DESIGN_CONFLICT on #1604):

    * git says NOT A REPOSITORY, or git is ABSENT -- there is no tracked
      document here, so the case being prevented cannot arise. No claim, no
      block. Absent means FileNotFoundError specifically: a git that exists
      but cannot be RUN is the failure case below, not this one.
    * git answers and reports the audit clean or untracked -- proceed.
    * git answers and reports it DIRTY, or FAILS for any other reason
      (permissions, a corrupt object store) -- refuse. A check that could not
      run is no evidence of absence, and collapsing that into "no claim" was
      the one reading that lets a fold destroy an edit git could have warned
      about.
    """

    try:
        status = subprocess.run(
            ["git", "status", "--porcelain", "--", audit_path.name],
            cwd=str(audit_path.parent),
            capture_output=True,
            check=False,
            text=True,
        )
    except FileNotFoundError:
        # No git at all: there is no tracked document here, so the case being
        # prevented cannot arise. This is the one launch failure that is an
        # ANSWER.
        return
    except OSError as exc:
        # git EXISTS but could not be run -- a permissions problem, a broken
        # interpreter, fork exhaustion. The check did not run, which is not
        # the same as it reporting nothing, and collapsing the two contradicted
        # the fail-loud rule this gate is written to (agent-review MEDIUM on
        # #1604, the twin of the DESIGN_CONFLICT fixed one round earlier on the
        # exit-code path).
        raise SystemExit(
            f"ci_audit_fragments: could not run git to check whether {audit_path} has "
            f"uncommitted changes ({exc!r}). A collect replaces the document, so this "
            "refuses rather than treating an unrun check as a clean tree."
        ) from exc
    if status.returncode != 0:
        _refuse_or_pass_unreadable_git_status(audit_path, status.stderr)
        return
    reported = status.stdout.strip()
    if not reported or reported.startswith("??"):
        return
    raise SystemExit(
        f"ci_audit_fragments: {audit_path} has uncommitted changes ({reported.split()[0]}); "
        "a collect REPLACES the document, so those edits would be lost with no commit to "
        "restore them. Commit or stash the audit, then re-run --collect."
    )

def _refuse_malformed(malformed: list[tuple[Path, str]], fragments_dir: Path) -> None:
    """Name every malformed fragment, then say why nothing was written."""

    _report_malformed(malformed, fragments_dir)
    print(
        f"ci_audit_fragments: {len(malformed)} malformed fragment(s); refusing to collect.",
        file=sys.stderr,
    )

def _report_malformed(malformed: list[tuple[Path, str]], fragments_dir: Path) -> None:
    for path, reason in malformed:
        print(f"BAD {path.relative_to(fragments_dir.parent)}: {reason}", file=sys.stderr)

def _reject_non_directory(fragments_dir: Path) -> None:
    """Refuse a path that exists but is not a directory.

    Only a MISSING directory is the clean "this repo has no audit yet"
    case. A regular file or symlink at that path is a broken invocation,
    and reporting it as clean would silently disable validation.
    """
    if fragments_dir.is_symlink():
        raise SystemExit(
            f"ci_audit_fragments: {fragments_dir} is a symlink; it is refused rather "
            "than followed. A collect unlinks every fragment it folds, so following a "
            "link would delete files in a directory nobody named on the command line. "
            "Point the run at the directory itself."
        )
    if fragments_dir.exists() and not fragments_dir.is_dir():
        raise SystemExit(
            f"ci_audit_fragments: {fragments_dir} exists but is not a directory; "
            "fragment validation cannot run against it."
        )
