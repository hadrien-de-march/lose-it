#!/usr/bin/env python3
"""Which deferred findings are about code that no longer exists? The proven-gone sweep of the open theme trackers.

It reads every open ``Deferred MEDIUM findings, theme <x>`` tracker, grades each finding of each open section GONE, LIVE
or UNPROVEN against main (``_tracker_proven_gone_evidence``), and writes the ledger that closes the sections whose every
finding is GONE. No model is called. It only READS GitHub and writes files under ``--out-dir``: it never posts, edits,
ticks, seals or closes anything. The ledger goes through a reviewed pull request like a hand-written one.

Written every run: ``report.json`` (each finding with its grade and reason) and ``counts.json``. Written only when a
section closes: ``ledger.md`` (for ``review.tracker_regrade_ledger_dir``) and ``body.md`` (the pull request's body).

Usage::

    python3 scripts/tracker_proven_gone.py --out-dir <dir> [--repo owner/name] [--max-sections 40] [--tracker N ...]

Exit 0: every open section was read. Exit 3: the files are written, but a tracker or a section named on stderr could
not be read. Exit 2: nothing could be read.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _deferral_original_main_fix import ledger_dir  # noqa: E402 -- sys.path bootstrap must precede the import
from _deferral_theme_close import SectionState  # noqa: E402
from _deferral_theme_sections import Section, ThemeSectionError, repo_permission  # noqa: E402
from _own_pr_review_state_manifest import section_originals  # noqa: E402
from _tracker_proven_gone_evidence import UNPROVEN, Corpus, Grade, grade  # noqa: E402
from _tracker_proven_gone_git import GitReadError, GitRepo  # noqa: E402
from _tracker_proven_gone_lane import lane_roots, removed_lane  # noqa: E402
from _tracker_proven_gone_ledger import (  # noqa: E402
    Finding,
    SectionRow,
    TrackerRow,
    closing_sections,
    counts,
    render_body,
    render_ledger,
)
from codex_own_pr._mdw_theme_close import open_theme_trackers  # noqa: E402
from deferral_tracker_listing import resolve_repo, run_gh, theme_state  # noqa: E402
from deferral_tracker_match import DuplicateCheckError  # noqa: E402

MAX_SECTIONS = 40
_RATE_LIMIT_RE = re.compile(r"rate limit|\bHTTP 429\b", re.IGNORECASE)


def grade_original(original: Mapping[str, object], source_sha: str, git: GitRepo, corpus: Corpus) -> Grade:
    """One finding's grade; a git read that fails raises :class:`GitReadError`."""
    path = str(original.get("file") or "")
    return grade(original, git.source(source_sha, path) if path else None, corpus, git.removal,
                 lambda: removed_lane(git, corpus, path, source_sha))


def grade_section(identity: str, ordinal: int, section: Section, git: GitRepo, corpus: Corpus) -> SectionRow:
    """Section *ordinal* of tracker *identity* (``owner/repo#N``), graded, or marked unreadable with the reason. A git
    read that fails leaves its finding UNPROVEN and marks the section too: that is no verdict on the finding."""
    row = SectionRow(ordinal, section.parent, section.source_sha)
    try:
        originals = section_originals(section, ordinal)
    except ValueError as exc:  # ManifestError: no finding of a half-read section is graded
        row.unreadable = " ".join(str(exc).split())
        return row
    for original in originals:
        try:
            judged = grade_original(original, section.source_sha, git, corpus)
        except GitReadError as exc:
            judged = Grade(UNPROVEN, f"git could not read its evidence: {' '.join(str(exc).split())}")
            row.unreadable = row.unreadable or f"finding {original['id']}: {judged.reason}"
        row.findings.append(Finding(f"{identity}.{original['id']}", original["file"], original["line"],
                                    original["text"], judged))
    return row


def grade_tracker(repo: str, number: int, read: Callable[[int], SectionState], git: GitRepo, corpus: Corpus,
                  ) -> TrackerRow:
    """One tracker's open sections. The ordinals are the places among ALL its counted sections, as the review and the
    watchdog number them. An unreadable tracker, or one a follow-up already sealed to close it, is skipped, named."""
    row = TrackerRow(number)
    try:
        state = read(number)
    except (DuplicateCheckError, ThemeSectionError) as exc:
        row.skipped = f"cannot be read: {' '.join(str(exc).split())}"
        return row
    if state.sealed_by is not None:
        row.skipped = f"sealed by #{state.sealed_by}, which closes it"
        return row
    open_keys = {(section.parent, section.index) for section in state.open_sections}
    row.sections = [grade_section(f"{repo.lower()}#{number}", ordinal, section, git, corpus)
                    for ordinal, section in enumerate(state.counted, 1) if (section.parent, section.index) in open_keys]
    return row


def sweep(repo: str, numbers: Sequence[int], read: Callable[[int], SectionState], git: GitRepo, corpus: Corpus,
          ) -> list[TrackerRow]:
    """Every tracker of *numbers* graded; once GitHub's rate limit refuses a read, the rest are skipped unasked."""
    rows: list[TrackerRow] = []
    limited = ""
    for position, number in enumerate(numbers, 1):
        row = TrackerRow(number, skipped=limited) if limited else grade_tracker(repo, number, read, git, corpus)
        if _RATE_LIMIT_RE.search(row.skipped):
            limited = "not read: GitHub's rate limit refused an earlier read"
        print(f"[{position}/{len(numbers)}] #{number}: {row.skipped or f'{len(row.sections)} open section(s)'}",
              file=sys.stderr, flush=True)
        rows.append(row)
    return rows


def write_outputs(out: Path, rows: Sequence[TrackerRow], main_sha: str, max_sections: int) -> dict[str, int]:
    """Every output file from ONE selection of closing sections; the ledger and body only when a section closes, and
    an earlier run's are removed."""
    closing, later = closing_sections(rows, max_sections)
    numbers = counts(rows, closing, later)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps({"main": main_sha, "trackers": [asdict(r) for r in rows]}, indent=1),
                                     encoding="utf-8")
    (out / "counts.json").write_text(json.dumps({"main": main_sha, **numbers}, indent=1) + "\n", encoding="utf-8")
    texts = {"ledger.md": render_ledger(closing, main_sha), "body.md": render_body(closing)} if closing else {}
    for name in ("ledger.md", "body.md"):
        if name in texts:
            (out / name).write_text(texts[name], encoding="utf-8")
        else:
            (out / name).unlink(missing_ok=True)
    return numbers


def exit_code(rows: Sequence[TrackerRow]) -> int:
    """0, or 2 when no tracker could be read, or 3 when one, or a section (named here on stderr), could not."""
    unread = [row for row in rows if row.skipped and not row.skipped.startswith("sealed by")]
    broken = [(row.number, section) for row in rows for section in row.sections if section.unreadable]
    for number, section in broken:
        print(f"#{number} section {section.ordinal} (parent #{section.parent}) cannot be read: {section.unreadable}",
              file=sys.stderr)
    if rows and len(unread) == len(rows):
        return 2
    return 3 if unread or broken else 0


def _args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--repo", help="owner/name (default: the checkout's repository)")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="the clone to read (default: the current one)")
    parser.add_argument("--ref", default="origin/main", help="the main branch to judge against (default: origin/main)")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--max-sections", type=int, default=MAX_SECTIONS, help="sections one ledger closes at most")
    parser.add_argument("--tracker", type=int, action="append", help="grade only these trackers")
    args = parser.parse_args(argv)
    if args.max_sections < 1:
        parser.error(f"--max-sections must be 1 or more, not {args.max_sections}")
    return args


def _corpus(git: GitRepo) -> Corpus:
    """Main's searchable text without the ledger directory its ``.hstack.yaml`` names, and the lane roots it names."""
    config, where = git.show(git.ref, ".hstack.yaml"), f"{git.ref}:.hstack.yaml"
    return git.corpus(ledger_dir(config, where), lane_roots(config, where))


def main(argv: Sequence[str] | None = None) -> int:
    args = _args(argv)
    try:
        repo = args.repo or resolve_repo()
        git = GitRepo(args.root, args.ref)
        main_sha, corpus = git.head(), _corpus(git)
        listed = sorted(open_theme_trackers(lambda command: run_gh(list(command)), repo))
    except (DuplicateCheckError, GitReadError, ValueError) as exc:  # ThemeSectionError is a ValueError
        print(f"tracker_proven_gone: nothing was graded: {exc}", file=sys.stderr)
        return 2
    permission = repo_permission(repo)
    wanted = [number for number in listed if not args.tracker or number in args.tracker]
    rows = sweep(repo, wanted, lambda number: theme_state(repo, number, permission), git, corpus)
    print(json.dumps(write_outputs(args.out_dir, rows, main_sha, args.max_sections)))
    return exit_code(rows)


if __name__ == "__main__":
    raise SystemExit(main())
