#!/usr/bin/env python3
"""Find an operator ruling that already answers the question you are about to ask.

Why this exists (measured 2026-09-09 in a consumer repository; the ``#NNNN``
numbers in this tool's comments are that repository's PRs and issues). An
agent-review verdict raised a DESIGN_CONFLICT offering two options. The PR's
owning session prompted the operator and was ruled **Option 1, "bound and
report"**, implemented it, and recorded the ruling in the code as an
``OPERATOR RULING 2026-09-09`` comment. Roughly an hour later a SECOND session
hit the same verdict, prompted the operator with the same two options, and was
ruled **Option 2** — the exact opposite. Both prompts genuinely reached the
operator; the divergence happened because the second prompt did not say that the
question had already been answered. Cost: one wasted implementation dispatch, a
near-revert of tested shipped work, and two contradictory rulings carrying the
same date. This is the "Search before you ask" rule of ``CLAUDE.md`` ("Prompting
the Operator"), made mechanical.

So: **before prompting the operator, search for an existing ruling.** This tool
searches the places rulings actually live and prints every hit with its date and
its source, so a session can see the existing answer BEFORE it asks.

Usage::

    python3 scripts/find_existing_ruling.py "per-account scorecard budget"
    python3 scripts/find_existing_ruling.py "budget" \\
        --file src/pkg/budgets.py --symbol per_account_budget

What it is NOT: it is a **DETECTOR, not a gate**. It takes no lock, blocks
nothing, and its exit code says whether the SEARCH ran — never whether you are
allowed to prompt. A hit is evidence to read, not an instruction to obey; the
judgement about whether an existing ruling covers your question stays yours.

Two properties are load-bearing and must not be softened:

* **It fails LOUD.** No ``2>/dev/null``, no ``|| true``, no bare ``except``. A
  search that silently returns nothing reads as "no ruling exists", which is the
  EXACT failure this tool exists to prevent — so any surface that could not be
  searched, and any ``gh`` response that does not match the schema this tool
  searched for, makes the whole run exit non-zero and names the cause.
* **It never claims completeness it does not have.** Every run prints what it
  searched AND what it did not, including the explicit ``gh`` result bound and
  the fact that pull requests are searched only because ``--include-prs`` is
  passed. The bound is REPORTED, never silently applied.

The two searched surfaces live beside this file: ``ruling_search_core.py`` (the
tracked tree) and ``ruling_search_github.py`` (issues, PR bodies, PR comments).

Exit codes:

* ``0`` — every requested surface was searched. Hits (possibly zero) are printed.
* ``1`` — a surface could NOT be searched (``gh`` missing/failed/malformed, git
  failed, a tracked file unreadable). Whatever hits were found are still
  printed, but the run is INCOMPLETE and says so. Never read a ``1`` as "no
  ruling exists".
* ``2`` — bad arguments (argparse).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ruling_search_core import (  # noqa: E402 — sys.path bootstrap must precede the import
    MARKER_PATTERN,
    Hit,
    RulingSearchError,
    SearchReport,
    _run,
    search_tree,
    topic_terms,
)
from ruling_search_github import (  # noqa: E402 — same bootstrap
    GH_TERM_CAP,
    gh_terms,
    resolve_repo,
    search_github,
)

__all__ = [
    "GH_TERM_CAP",
    "MARKER_PATTERN",
    "RulingSearchError",
    "build_parser",
    "display_line",
    "gh_terms",
    "main",
    "topic_terms",
]

# Printed-line width. A ruling written into an MPP prompt can be a single
# 4,000-character markdown line, which buries every other hit under one wall of
# text. The excess is trimmed for DISPLAY ONLY and the trim is ANNOUNCED on the
# line itself — nothing here ever narrows what was SEARCHED.
DISPLAY_WIDTH = 240


def display_line(line: str) -> str:
    """One context line, trimmed for width with the trim ANNOUNCED, never silent."""
    if len(line) <= DISPLAY_WIDTH:
        return line
    return f"{line[:DISPLAY_WIDTH]} … [+{len(line) - DISPLAY_WIDTH} chars trimmed for display]"


def _print_hits(hits: list[Hit], max_hits: int) -> None:
    ordered = sorted(hits, key=lambda hit: (-hit.score, hit.date or "", hit.location))
    shown = ordered[:max_hits]
    print(f"HITS: {len(ordered)} ruling marker(s) relevant to this topic", end="")
    if len(shown) < len(ordered):
        print(f" (showing the {len(shown)} highest-scoring; "
              f"{len(ordered) - len(shown)} more NOT shown — raise --max-hits)")
    else:
        print("")
    for hit in shown:
        print(f"\n--- [{hit.source}] {hit.location}  date={hit.date or 'UNDATED'} "
              f"score={hit.score}")
        for line in hit.text.split("\n"):
            print(f"    {display_line(line)}")


def _print_report(report: SearchReport) -> None:
    print("\n=== SEARCHED ===")
    for line in report.searched:
        print(f"  * {line}")
    print("=== NOT SEARCHED (this run makes NO claim about these) ===")
    for line in report.not_searched or ["  (nothing beyond the bounds named above)"]:
        print(f"  * {line}")
    if report.failures:
        print("=== FAILED (the run is INCOMPLETE — do NOT read it as 'no ruling exists') ===")
        for line in report.failures:
            print(f"  * {line}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="find_existing_ruling.py",
        description="Search for an operator ruling that already answers your question.",
    )
    parser.add_argument("topic", nargs="?", default="", help="free-text topic of the question")
    parser.add_argument("--file", default=None, help="repo-relative file the question is about")
    parser.add_argument("--symbol", default=None, help="function/class the question is about")
    parser.add_argument("--repo", default=None, help="owner/name (default: `gh repo view`)")
    parser.add_argument("--gh-limit", type=int, default=25, help="results per gh query (default 25)")
    parser.add_argument("--max-hits", type=int, default=25, help="hits printed (default 25)")
    parser.add_argument("--no-gh", action="store_true", help="skip the GitHub surface")
    parser.add_argument("--repo-root", default=None, help="repo root (default: this file's repo)")
    return parser


def _terms_for(args: argparse.Namespace) -> list[str]:
    terms = topic_terms(str(args.topic))
    if args.symbol:
        terms.extend(topic_terms(str(args.symbol)))
    if args.file:
        terms.extend(topic_terms(Path(str(args.file)).stem))
    return terms


def _search_all(args: argparse.Namespace, repo_root: Path, terms: list[str]) -> SearchReport:
    report = SearchReport()
    symbol = str(args.symbol) if args.symbol else None
    scoped = str(args.file) if args.file else None
    try:
        search_tree(repo_root, terms, symbol, scoped, report)
    except RulingSearchError as exc:
        report.failures.append(f"in-tree search FAILED: {exc}")
    if args.no_gh:
        report.not_searched.append(
            "github: SKIPPED by --no-gh — no issue, PR body or PR comment was searched"
        )
        return report
    try:
        repo = str(args.repo) if args.repo else resolve_repo(repo_root)
        search_github(repo, terms, symbol, int(args.gh_limit), repo_root, report)
    except RulingSearchError as exc:
        report.failures.append(f"github search FAILED: {exc}")
    return report


def _repo_root(args: argparse.Namespace) -> Path:
    """``--repo-root``, else the work tree holding this script AS INVOKED.

    Asked of git from the UNRESOLVED script directory, never derived as
    ``Path(__file__).resolve().parent.parent``: a repository whose ``scripts/``
    entries are symlinks into ``templates/scripts/`` resolves that to
    ``templates/``, and the default search would silently skip the root
    ``CLAUDE.md``, ``docs/`` and every source tree. A failure to locate the
    repository raises; it is never read as an empty tree.
    """
    if args.repo_root:
        return Path(str(args.repo_root))
    here = Path(__file__).absolute().parent
    return Path(_run(["git", "rev-parse", "--show-toplevel"], here).strip())


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.topic and not args.file and not args.symbol:
        parser.error("give a topic, a --file, or a --symbol — an empty query matches everything")
    terms = _terms_for(args)
    if not terms:
        parser.error(
            "the topic reduced to zero discriminating terms (all stopwords or <3 chars); "
            "an unbounded query would report every ruling in the tree"
        )
    try:
        repo_root = _repo_root(args)
    except RulingSearchError as exc:
        print(f"find_existing_ruling: INCOMPLETE — could not locate the repository to search: {exc}",
              file=sys.stderr)
        return 1
    report = _search_all(args, repo_root, terms)
    print(f"QUERY terms: {sorted(set(terms))}")
    _print_hits(report.hits, int(args.max_hits))
    _print_report(report)
    if report.failures:
        print("\nfind_existing_ruling: INCOMPLETE — see FAILED above.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
