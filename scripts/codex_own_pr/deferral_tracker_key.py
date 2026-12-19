"""The ONE idempotency key every deferral-tracker producer files under (hstack#1691).

Two producers file ``deferred-medium`` trackers for the same parent: the agent
executing Rule 3 before the merge (``own-pr.md``), and the post-merge watchdog
(``medium_defer_watchdog.py``). Each used to decide "is there already a
tracker?" by its own rule. The watchdog asked whether an existing issue's BODY
parsed back into the verdict's exact finding records; the agent asked for the
exact title. So an agent tracker whose body the watchdog could not parse was
invisible to it, and the watchdog filed a second tracker beside an OPEN first
one. TravelVibeManager accumulated eight such pairs, minutes apart, with an
identical title, label and Source SHA (#184/#186 ... #208/#209). The measured
cause there was an agent-copied ``### MEDIUM (1)`` severity heading. The class
is any body shape one producer writes and the other does not read.

The key is the one CLAUDE.md Rule 3.1 already prescribes: the exact title
``Deferred MEDIUM findings from #<parent>``, searched across ALL issue states.
An OPEN exact-title match is reused. A CLOSED-only match is a resolved tracker
and is NOT reused; a fresh one is filed. The title is chosen because it is the
one field every producer writes identically and nobody's parser has to agree
with anybody else's to read it.

``lookup_or_create_tracker`` is the single entry point. The watchdog calls it
with an injectable ``run_gh``. The agent calls it through this module's CLI
(``PYTHONPATH=scripts python3 -m codex_own_pr.deferral_tracker_key``). So
whichever producer runs second finds the first one's tracker, in either order.

The CLI's optional ``--verdict-file`` (hstack#3468) is the agent's equivalent of
the Claude daemon copying the verdict's ``### MEDIUM`` section with awk: the
merge gate needs each finding record verbatim, and an agent that retypes the
body drops characters (on #3464 the verdict's outer double-backtick code span),
so the helper refuses a body that does not carry every MEDIUM finding line
exactly as the verdict printed it, before it looks up or files anything.

With ``--verdict-file`` a FILED tracker also carries the originals manifest
(hstack#4702, round 5 of #4704, ``_own_pr_review_state_manifest``): one
machine-written block listing each MEDIUM row of that verdict as round 1, which
a follow-up's review grades instead of parsing the body's Markdown. A reused
tracker is not rewritten here; a repeat round appends through
``deferral_restamp.py``. The manifest is written ONLY when the base branch
declares the reviewer able to grade it (``review.grades_originals: true``,
round 8 of #4704); otherwise the tracker is filed without one and its
follow-up keeps the in-place fix. The verbatim check runs either way.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from _own_pr_review_state_citations import _indent_of, _severity_findings_text
from _own_pr_review_state_fingerprint import _is_record_shaped
from _own_pr_review_state_manifest import ManifestError, add_round, parse_manifest
from _own_pr_review_state_policy import ReviewKnobError, read_review_grades_originals

from codex_own_pr._daemon_orchestrate_defer import (
    _TITLE_PASS_FIELDS,
    DEFERRED_MEDIUM_LABEL,
    OrchestrateDeferError,
    _exact_title_matches,
    _refuse_saturated_page,
    _row_tracker_label_names,
    _validate_issue_row,
    _validated_issue_number,
    _validated_issue_rows,
    _validated_issue_state,
)
from codex_own_pr._gh_backoff_sibling import failure_text, run_gh
from codex_own_pr._gh_cli import gh_executable

GhRunner = Callable[[Sequence[str]], str]

#: A page this full cannot rule out a match beyond it, so it is refused rather
#: than read as the whole set. Under the 16 KB theme cap and the split (OPERATOR RULINGS 2026-12-13,
#: DECIDED c7666382663 and c7666578944) one theme title is carried by MANY trackers, open and closed:
#: a consumer theme held 111 open trackers after one split, and the old 100-row window refused every
#: deferral of that theme. 1000 is the most results GitHub's issue search returns, so a page that fills
#: it still cannot be read whole and is still refused.
TITLE_SEARCH_LIMIT = 1000


@dataclass(frozen=True)
class TrackerResolution:
    """The tracker a producer must cross-link, and whether this call filed it."""

    number: int
    created: bool
    #: The reused tracker's LIVE body, or ``""`` for one this call filed.
    body: str = ""


def exact_title_query(title: str) -> list[str]:
    """Rule 3.1's query: the exact title, in every issue state."""
    return ["--state", "all", "--search", f'"{title}" in:title']


def _parsed_json(run_gh: GhRunner, args: Sequence[str]) -> object:
    """Parse gh JSON; an empty or unparseable reply is refused, never read as "none"."""
    raw = run_gh(args)
    if not raw.strip():
        raise OrchestrateDeferError(
            f"gh returned an EMPTY response for args={list(args)!r}; refusing to "
            "read 'could not look' as 'no tracker exists', which files a duplicate"
        )
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OrchestrateDeferError(
            f"could not parse gh JSON for args={list(args)!r}: {exc}; raw={raw[:200]!r}"
        ) from exc


def _exact_title_candidates(run_gh: GhRunner, *, repo: str, title: str) -> list[int]:
    """Every OPEN exact-title issue on the search page, oldest first."""
    open_matches, _closed = exact_title_numbers(run_gh, repo=repo, title=title)
    return open_matches


def exact_title_numbers(run_gh: GhRunner, *, repo: str, title: str) -> tuple[list[int], list[int]]:
    """Every exact-title issue on the search page as (OPEN, CLOSED) numbers, oldest first; a full page refuses."""
    query = exact_title_query(title)
    rows = _parsed_json(run_gh, [
        "issue", "list", "--repo", repo, *query,
        "--json", ",".join(_TITLE_PASS_FIELDS), "--limit", str(TITLE_SEARCH_LIMIT),
    ])
    validated = _validated_issue_rows(
        rows, repo=repo, query=query, required_fields=(("state", str), ("title", str))
    )
    if len(validated) >= TITLE_SEARCH_LIMIT:
        _refuse_saturated_page(
            repo=repo, query=query, limit=TITLE_SEARCH_LIMIT, what=f"the exact title {title!r}"
        )
    context = f"gh issue list for {repo} with {query!r} returned"
    return _exact_title_matches(validated, title=title, context=context)


def _live_open_title_row(
    run_gh: GhRunner, *, repo: str, number: int, title: str
) -> dict[str, object] | None:
    """``number``'s live row if it is still OPEN under exactly ``title``, else ``None``.

    The search page is a snapshot: a tracker closed or retitled since would
    otherwise be reused, and a closed one is a resolved tracker (Rule 3.1).
    """
    context = f"gh issue view for {repo} issue #{number} returned"
    row = _validate_issue_row(
        _parsed_json(run_gh, [
            "issue", "view", str(number), "--repo", repo, "--json", "number,state,title,labels,body",
        ]),
        context=context,
    )
    if _validated_issue_number(row, context=context, position="") != number:
        raise OrchestrateDeferError(f"{context} {row!r:.120}, not issue #{number}")
    state = _validated_issue_state(row, number=number, context=context)
    if state != "OPEN" or row.get("title") != title:
        return None
    return row


def _ensure_reused_tracker_labelled(run_gh: GhRunner, *, repo: str, row: dict[str, object]) -> None:
    """Label a reused exact-title issue that carries no tracker label.

    The merge gate refuses a cross-link to an unlabelled tracker, and the
    label is what the watchdog's text-independent scan finds a tracker by.
    """
    if _row_tracker_label_names(row):
        return
    ensure_tracker_label(run_gh, repo=repo)
    run_gh(["issue", "edit", str(row["number"]), "--repo", repo, "--add-label", DEFERRED_MEDIUM_LABEL])


def open_exact_title_tracker(run_gh: GhRunner, *, repo: str, title: str) -> TrackerResolution | None:
    """The oldest issue still OPEN under exactly ``title`` (labelled, with its live body), or ``None``."""
    for number in _exact_title_candidates(run_gh, repo=repo, title=title):
        row = _live_open_title_row(run_gh, repo=repo, number=number, title=title)
        if row is not None:
            _ensure_reused_tracker_labelled(run_gh, repo=repo, row=row)
            return TrackerResolution(number=number, created=False, body=str(row.get("body") or ""))
    return None


def lookup_or_create_tracker(
    run_gh: GhRunner, *, repo: str, title: str, create: Callable[[], int]
) -> TrackerResolution:
    """Reuse the OPEN exact-title tracker, or file one through ``create``.

    ``create`` is the caller's filing step, so the watchdog keeps its own body
    and cache bookkeeping while the KEY stays shared.
    """
    existing = open_exact_title_tracker(run_gh, repo=repo, title=title)
    if existing is not None:
        return existing
    return TrackerResolution(number=create(), created=True)


def ensure_tracker_label(run_gh: GhRunner, *, repo: str) -> None:
    """Provision ``deferred-medium``; only "already exists" is tolerated (hstack#1480)."""
    try:
        run_gh([
            "label", "create", DEFERRED_MEDIUM_LABEL, "--repo", repo,
            "--color", "BFD4F2",
            "--description", "A MEDIUM agent-review finding deferred to a follow-up PR",
        ])
    except OrchestrateDeferError as exc:
        if "already exists" in str(exc).lower():
            return
        raise


def create_tracker_issue(run_gh: GhRunner, *, repo: str, title: str, body: str) -> int:
    """File a labelled tracker and return its number, parsed from gh's URL."""
    ensure_tracker_label(run_gh, repo=repo)
    out = run_gh([
        "issue", "create", "--repo", repo,
        "--title", title, "--body", body, "--label", DEFERRED_MEDIUM_LABEL,
    ])
    match = re.search(r"/issues/(\d+)\b", out.strip())
    if not match:
        raise OrchestrateDeferError(f"could not parse tracking-issue number from gh output: {out!r}")
    return int(match.group(1))


#: The longest one ``gh`` call of a deferral may run (hstack#6659: a deferral holds the theme lock while it reads, so
#: one hung call held back every deferral of the theme). ``_daemon_defer_review.GH_CALL_TIMEOUT_SECONDS`` matches it.
GH_CALL_TIMEOUT_SECONDS = 120


def _default_run_gh(args: Sequence[str]) -> str:
    try:  # a transport failure is retried first, bounded (hstack#6720); a hung call is not (hstack#6659)
        result = run_gh([gh_executable(), *args], timeout=GH_CALL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise OrchestrateDeferError(f"gh {list(args)!r} did not answer within {GH_CALL_TIMEOUT_SECONDS} s; "
                                    "refused rather than waited on (hstack#6659)") from exc
    if result.returncode != 0:
        raise OrchestrateDeferError(f"gh {list(args)!r} exited {result.returncode}: {failure_text(result)}")
    return result.stdout


def verdict_medium_record_lines(verdict: str) -> list[str]:
    """Each line of the verdict's MEDIUM finding records, as printed, continuations included.

    The section text comes from the parser ``own_pr_review_state`` classifies the
    same verdict with, so both agree on what the MEDIUM set is. A record is an
    opener (a list-item line) plus every following line indented past it,
    which keeps a ``<details>`` fix proposal and drops the ``_None._`` marker or
    a footer. Lines come back VERBATIM, dedented by the opener's own indent
    only, with every blank line that falls INSIDE a record: a theme section is
    these lines joined, and the merge gate reads its records with
    ``finding_record_spans``, which closes a record at a Markdown heading. A
    stripped snippet line ``  # a/b.sh`` became the heading ``# a/b.sh`` and
    cut the record short, so the gate refused hstack#5723's deferral.
    """
    lines: list[str] = []
    opener_indent: int | None = None
    blanks: list[str] = []
    for line in _severity_findings_text(verdict, "MEDIUM").splitlines():
        if not line.strip():
            blanks.append(line)
            continue
        if opener_indent is not None and _indent_of(line) > opener_indent:
            lines.extend(blank[opener_indent:] for blank in blanks)
            lines.append(line[opener_indent:])
        elif _is_record_shaped(line):
            opener_indent = _indent_of(line)
            lines.append(line[opener_indent:])
        else:
            opener_indent = None
        blanks = []
    return lines


def missing_verbatim_lines(lines: Sequence[str], body: str) -> list[str]:
    """The ``lines`` that ``body`` does not contain character for character.

    Whitespace runs are collapsed on both sides, the merge gate's own rule for a
    finding record (``" ".join(description.split())``), so re-indenting or
    re-wrapping a record is not a refusal here that the gate would not make.
    """
    haystack = " ".join(body.split())
    return [line for line in lines if " ".join(line.split()) not in haystack]


def verbatim_refusal(verdict_path: str, body_path: str, body: str) -> str | None:
    """Why ``body`` must not be filed, or ``None`` when it carries every MEDIUM line verbatim."""
    try:
        with open(verdict_path, encoding="utf-8") as handle:
            verdict = handle.read()
    except OSError as exc:
        return (
            f"cannot read --verdict-file {verdict_path}: {exc}; save the parent's current-head "
            "'## Agent Review' comment body there"
        )
    lines = verdict_medium_record_lines(verdict)
    if not lines:
        emptiness = " (the file is blank)" if not verdict.strip() else ""
        return f"no MEDIUM findings in {verdict_path}; nothing to defer{emptiness}"
    missing = missing_verbatim_lines(lines, body)
    if not missing:
        return None
    return "\n".join([
        f"the tracker body does not carry {len(missing)} of the verdict's {len(lines)} MEDIUM finding line(s) "
        "verbatim; nothing was looked up or filed.",
        f"  verdict file: {verdict_path}",
        f"  body file:    {body_path}",
        *(f"  missing line: {line.strip()}" for line in missing),
        "Copy each finding line from the verdict exactly as printed, double backticks included; "
        "do not retype, re-wrap or re-quote it.",
    ])


def filed_body(body: str, verdict_path: str | None, *, grades_originals: bool) -> str:
    """The body to file: plus the round-1 originals manifest when ``--verdict-file`` is given AND the
    reviewer grades originals (``review.grades_originals``); a :class:`ManifestError` refuses.

    Round 9 of #4704: a supplied body that already carries a manifest block
    (or a malformed one) is REFUSED under either capability, never stripped:
    only this helper writes the block, so a capability that is off never lets
    one reach the issue, and an on one never merges a hand-copied block.
    """
    if parse_manifest(body) is not None:
        raise ManifestError(
            "the supplied tracker body already carries an originals manifest block; only this helper writes "
            "one (from --verdict-file, when the base sets review.grades_originals): remove it from --body-file"
        )
    if verdict_path is None or not grades_originals:
        return body
    with open(verdict_path, encoding="utf-8") as handle:
        verdict = handle.read()
    try:
        return add_round(body, 1, verdict, create=True)
    except ManifestError as exc:
        raise ManifestError(f"originals manifest: {exc}") from exc


def argument_refusal(args: argparse.Namespace, body: str) -> str | None:
    """Why the CLI must not look anything up, or ``None``: the verbatim check, and (round 9 of #4704)
    a ``--verdict-file`` without ``--base-ref``, whose capability would otherwise come from a guessed base."""
    if args.verdict_file is None:
        return None
    if not args.base_ref:
        return (
            "--verdict-file needs --base-ref <the parent PR's baseRefName>, the base deferral_restamp.py reads "
            "too, so a stacked PR files and re-stamps under one policy; nothing was looked up or filed"
        )
    return verbatim_refusal(args.verdict_file, args.body_file, body)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--repo", required=True, help="owner/repo")
    parser.add_argument("--title", required=True, help="exact tracker title, e.g. 'Deferred MEDIUM findings from #12'")
    parser.add_argument("--body-file", required=True, help="tracker body, used only when a new issue is filed")
    parser.add_argument(
        "--verdict-file",
        help="parent's current-head Agent Review comment body; refuse a body missing any of its MEDIUM lines",
    )
    parser.add_argument(
        "--base-ref",
        help="the parent PR's actual base branch (its baseRefName), whose .hstack.yaml "
        "review.grades_originals decides the manifest; required with --verdict-file",
    )
    return parser


def main(
    argv: Sequence[str] | None = None, *, run_gh: GhRunner = _default_run_gh,
    read_capability: Callable[[str], bool] = read_review_grades_originals,
) -> int:
    """CLI for the agent's Rule-3 step: print ``{"number": N, "created": bool}``."""
    args = _parser().parse_args(argv)
    with open(args.body_file, encoding="utf-8") as handle:
        body = handle.read()
    refusal = argument_refusal(args, body)
    if refusal is not None:
        print(f"deferral_tracker_key: {args.repo} {args.title!r}: {refusal}", file=sys.stderr)
        return 1
    try:
        grades = args.verdict_file is not None and read_capability(args.base_ref)
        to_file = filed_body(body, args.verdict_file, grades_originals=grades)
        resolution = lookup_or_create_tracker(
            run_gh, repo=args.repo, title=args.title,
            create=lambda: create_tracker_issue(run_gh, repo=args.repo, title=args.title, body=to_file),
        )
    except (ManifestError, OrchestrateDeferError, ReviewKnobError) as exc:
        print(f"deferral_tracker_key: {args.repo} {args.title!r}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"number": resolution.number, "created": resolution.created}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
