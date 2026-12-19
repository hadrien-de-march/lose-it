"""Split out of medium_defer_watchdog to keep both under the size cap (#1489); medium_defer_watchdog
re-exports these names.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from typing import TYPE_CHECKING

from codex_own_pr._daemon_orchestrate_defer import (
    OrchestrateDeferError,
    _without_canonical_review_footer,
)
from codex_own_pr._mdw_config import (
    _FINDING_RECORD_RE,
    GhRunner,
    _gh_json,
    _verdict_severity_header,
)
from codex_own_pr._mdw_policy import (
    _citation_count,
    _finding_records,
    _medium_policy_from_config,
    _tracker_record_parses,
    _unwrap_code_span,
)

if TYPE_CHECKING:
    pass


def _comparable_record(record: str) -> str:
    """One finding record reduced to what two producers must agree on.

    Tracker identity is the FINDING, not the Markdown a producer happened to
    write it in. Two differences that render identically made a correct
    hand-filed tracker fail the multiset match and earned a watchdog duplicate
    beside it 98 seconds later (hstack#1865): a bullet HARD-WRAPPED across
    lines, which ``_finding_records`` returns carrying the newlines while this
    module's own single-line bullet has none, and the dropped code-span wrapper
    above. Collapsing whitespace and unwrapping one span answers both, on BOTH
    sides, so a tracker the watchdog itself wrote still matches.

    A string this does not recognise as a record is returned whitespace-collapsed
    rather than dropped: an unparseable record must stay DIFFERENT from every
    other record. Collapsing two of them together would accept a tracker that
    records something else as if it recorded the deferral.
    """

    collapsed = " ".join(record.split())
    match = _FINDING_RECORD_RE.fullmatch(collapsed)
    if match is None:
        return collapsed
    return f"- {match.group(1)} {_unwrap_code_span(match.group(2))}"


def _tracker_records_match_expected(
    block: str, expected_finding_records: tuple[str, ...]
) -> bool:
    """Match either valid interpretation of an ambiguous final footer line.

    The authoritative verdict records disambiguate the footer ambiguity
    ``_tracker_record_parses`` leaves open: accept the tracker when either
    reading is an exact multiset match. No finding is discarded merely because
    its prose looks like publisher text.

    Both sides are compared through ``_comparable_record`` so the match survives
    the cosmetic Markdown differences documented there. The multiset is otherwise
    unchanged: exact, count-preserving, and still the only thing that ties a
    tracker to this head's findings.
    """

    expected = Counter(
        _comparable_record(record) for record in expected_finding_records
    )
    return any(
        Counter(_comparable_record(record) for record in records) == expected
        for records in _tracker_record_parses(block)
    )


# How much of a records rendering a rejection log line may carry. A finding
# record is a whole Markdown bullet and a tracker may hold several, so the
# unbounded form buries the sweep log in one PR's prose; the marker below makes
# the cut explicit rather than leaving a reader guessing whether the tail
# differed.
_REJECTION_RECORD_CHARS = 240


# Hex characters of the whole-rendering digest carried by a line the cap DID
# cut. Wide enough that two record sets sharing a 240-character prefix will not
# also share a digest, narrow enough to read mid-sentence rather than as a wall
# of hex.
_REJECTION_DIGEST_CHARS = 12


def _render_records(records: tuple[str, ...]) -> str:
    r"""One bounded, INJECTIVE line naming every record, or ``(none)``.

    Injective is the whole point. The rejection quotes the tracker's records
    beside the current-head verdict's, so a rendering that maps two DIFFERENT
    record sets onto the same text hands the operator two sides that read as
    equal and a log line that no longer states a cause (hstack#1529).

    ``json.dumps`` replaces a hand-rolled newline escape that was not injective:
    a record holding the two characters ``\`` ``n`` and a record holding a real
    continuation newline both printed as ``\n``, and a record containing the old
    ``" || "`` separator printed as two records. JSON escapes the backslash
    itself, so those two records stay distinct; it quotes and comma-joins the
    records, so no record can forge the separator; and it is ASCII-only by
    default, so nothing a tracker body carries can leak a raw newline, ``\r``,
    U+0085 or U+2028 into what must remain ONE log line.

    Truncation is inherently non-injective, so a line the cap cut also carries a
    digest of the whole rendering taken BEFORE the cut. Two records differing
    only past character 240 previously printed the same prefix AND the same
    dropped-character count -- the difference that caused the rejection was
    absent from the log entirely.
    """

    if not records:
        return "(none)"
    rendered = json.dumps(list(records))
    if len(rendered) <= _REJECTION_RECORD_CHARS:
        return rendered
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    dropped = len(rendered) - _REJECTION_RECORD_CHARS
    return (
        f"{rendered[:_REJECTION_RECORD_CHARS]}"
        f"[...{dropped} more chars, sha256:{digest[:_REJECTION_DIGEST_CHARS]}]"
    )


def _records_mismatch_reason(
    block: str, expected_finding_records: tuple[str, ...]
) -> str:
    """Why this tracker's records are not the current head's, in full.

    The bare verdict ("they differ") named neither side, so the sweep log proved
    a tracker had been rejected without saying what would have made it match, and
    the operator had to re-derive both sides by hand from a merged PR and an
    issue body (hstack#1526). Both are quoted here, each with its count, so the
    log line alone is diagnosable.
    """
    parses = _tracker_record_parses(block)
    found = (
        "no reading of its findings section yields valid records"
        if not parses
        else f"records {len(parses[0])} finding(s) {_render_records(parses[0])}"
    )
    return (
        f"its finding records differ from the current-head verdict's: it {found}, "
        f"while the verdict declares {len(expected_finding_records)} finding(s) "
        f"{_render_records(expected_finding_records)}"
    )


def _validated_finding_records(
    verdict_body: str, sections: tuple[str, ...]
) -> tuple[str, ...]:
    """Validate declared section counts against copied finding records.

    The watchdog is a recovery boundary: a truncated verdict must fail closed,
    never create a tracker that silently records fewer defects than the
    authoritative header declared.
    """

    findings_body = _without_canonical_review_footer(verdict_body)
    records: list[str] = []
    for section in sections:
        header = _verdict_severity_header(findings_body, section)
        declared = int(header["count"])
        tail = findings_body[header.end():]
        next_header = re.search(r"(?m)^### ", tail)
        block = tail[:next_header.start()] if next_header else tail
        parsed = _finding_records(block)
        # ``-1`` is a deliberate "did not parse" sentinel for the diagnostic
        # below, not a count. It and ``citations`` share one root cause when both
        # look wrong: ``_finding_records`` runs the SAME citation cross-check
        # internally, so a miscount there returns None here too (hstack#1572).
        record_count = -1 if parsed is None else len(parsed)
        citation_count = _citation_count(block)
        if parsed is None or declared != record_count or declared != citation_count:
            raise OrchestrateDeferError(
                "current-head Agent Review finding-count mismatch for "
                f"{section}: declared={declared} records={record_count} "
                f"citations={citation_count}; refusing to recover a truncated "
                "or malformed findings section"
            )
        records.extend(parsed)
    return tuple(records)


def _premerge_base_sha(
    run_gh: GhRunner,
    *,
    repo: str,
    pr_number: int,
    merge_commit_sha: str,
) -> str:
    """Walk first parents past every commit associated with this PR.

    Merge/squash commits stop after one parent. Rebase merges can leave a chain
    of PR-associated commits; walking that chain prevents reading policy from
    a PR-modified commit instead of the pre-merge base.
    """

    current = merge_commit_sha
    for _depth in range(256):
        candidate = _first_parent_sha(run_gh, repo=repo, sha=current, pr_number=pr_number)
        if not _commit_associated_with_pr(run_gh, repo=repo, sha=candidate, pr_number=pr_number):
            return candidate
        current = candidate
    raise OrchestrateDeferError(
        f"PR #{pr_number} pre-merge base walk exceeded 256 associated commits"
    )


def _first_parent_sha(run_gh: GhRunner, *, repo: str, sha: str, pr_number: int) -> str:
    current = sha
    record = _gh_json(run_gh, ["api", f"repos/{repo}/commits/{current}"])
    if not isinstance(record, dict):
        raise OrchestrateDeferError(
            f"commit lookup for {current} returned non-object {record!r}"
        )
    parents = record.get("parents")
    if not isinstance(parents, list) or not parents:
        raise OrchestrateDeferError(
            f"commit {current} has no readable first parent; cannot derive "
            f"PR #{pr_number} pre-merge base policy"
        )
    first = parents[0]
    candidate = str(first.get("sha") if isinstance(first, dict) else "")
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", candidate):
        raise OrchestrateDeferError(
            f"commit {current} returned invalid first-parent SHA {candidate!r}"
        )
    return candidate


def _commit_associated_with_pr(run_gh: GhRunner, *, repo: str, sha: str, pr_number: int) -> bool:
    candidate = sha
    associated = _gh_json(
        run_gh,
        [
            "api",
            "-H",
            "Accept: application/vnd.github+json",
            f"repos/{repo}/commits/{candidate}/pulls?per_page=100",
        ],
    )
    if not isinstance(associated, list):
        raise OrchestrateDeferError(
            f"associated-PR lookup for commit {candidate} returned "
            f"non-list {associated!r}"
        )
    return any(
        isinstance(row, dict) and row.get("number") == pr_number
        for row in associated
    )


def _medium_blocks_merge_at_merge(
    run_gh: GhRunner,
    *,
    repo: str,
    pr_number: int,
    merge_commit_sha: str,
) -> bool:
    base_sha = _premerge_base_sha(
        run_gh,
        repo=repo,
        pr_number=pr_number,
        merge_commit_sha=merge_commit_sha,
    )
    source = f"{repo}@{base_sha}:.hstack.yaml (pre-merge base of PR #{pr_number})"
    try:
        config_text = run_gh(
            [
                "api",
                "-H",
                "Accept: application/vnd.github.raw+json",
                f"repos/{repo}/contents/.hstack.yaml?ref={base_sha}",
            ]
        )
    except OrchestrateDeferError as exc:
        raise OrchestrateDeferError(f"could not read {source}: {exc}") from exc
    return _medium_policy_from_config(config_text, source=source)


def _resolve_repo(run_gh: GhRunner) -> str:
    raw = run_gh(
        ["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"]
    ).strip()
    if not raw:
        raise OrchestrateDeferError("cannot resolve gh repo slug (gh repo view)")
    return raw
