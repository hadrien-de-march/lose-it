"""A MEDIUM that cites only the PR description goes into its section ticked once its claim is gone (row 6).

Founders' programme ``medium-followups`` (QuantTradingPoule#26200, ``docs/plans/medium_followups.md`` Prompt 8/13). A
finding that cites no file quotes the PR description, and after the merge that description is history: no follow-up
can fix it. So the builder corrects the description BEFORE the merge (an edit of the description is not a push and
keeps the verdict), and every section writer renders its finding lines through :func:`checked_lines`, which reads the
description's live text and its earlier versions (the PR's ``userContentEdits``, each the full body of one version):

* a *claim* is a quote of the finding (a code span, or a span in double or curly quotes, read inside the code span
  the verdict renderer wraps the description in) that some version held;
* every claim gone from the live text: the record moves, verbatim, under :data:`FIXED_HEADING` (a non-originals
  heading, ``_deferral_tracker_grammar.NON_ORIGINALS_HEADING_RE``), followed by a ``fixed in the description`` line
  naming the removed claim, so no follow-up grades it;
* a claim still in the live text, or no claim readable: an ordinary open original, and stderr says which;
* a record that cites a file: an ordinary open original, never checked.

The finding is recognised by what it cites, not by a class: hstack's verdict format has no ``pr-description`` class
yet. A null ``file`` renders as ``[(unspecified)]`` (``agent-review.sh``); a ``PR description`` or ``PR body`` label
reads the same. When nothing moves, the lines are byte-identical to ``verdict_medium_record_lines``, the section every
writer posted before. When EVERY record would move, nothing moves: a section with no original cannot be read
(``parse_manifest`` refuses an empty manifest), so they stay open, and stderr says so. When the description cannot
be read, nothing moves either, and stderr names the cause: an open original is what every writer posted before.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence

from _deferral_tracker_grammar import statement_before_proposal
from _own_pr_review_state_records import FINDING_CITATION_RE, SEVERITY_TOKEN_RE

from codex_own_pr import deferral_tracker_key as dtk
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError

GhRunner = Callable[[list[str]], str]  # a list: every writer's runner (deferral_restamp takes list[str]) accepts it

#: The heading the moved records sit under; ``NON_ORIGINALS_HEADING_RE`` reads its block as holding no original.
FIXED_HEADING = "### Fixed in the description"
#: The evidence line's opening words under each moved record.
EVIDENCE = "fixed in the description"
#: A citation that names no file: empty, ``(unspecified)``, or the PR description or body (parentheses optional).
_NO_FILE_RE = re.compile(r"(?i)\(?\s*(?:unspecified|(?:pr|pull\s+request)\s+(?:description|body))?\s*\)?")
_QUOTE_RES = (
    re.compile(r"(`+)(?P<q>[^`\n](?:.*?[^`\n])?)\1(?!`)"),
    re.compile(r"\u201c(?P<q>[^\u201d\n]+)\u201d"),
    re.compile(r'"(?P<q>[^"\n]+)"'),
)
#: A shorter quote (``x``, ``--fix``) matches too much prose to stand for a claim.
MIN_CLAIM_CHARS = 6
_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
    "pullRequest(number:$number){body userContentEdits(first:100){nodes{diff}}}}}"
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def records(lines: Sequence[str]) -> list[list[str]]:
    """``verdict_medium_record_lines`` cut into records: an unindented line opens one; indented and blank lines
    continue it (that function dedents each opener to column 0 and keeps blank lines only inside a record)."""
    found: list[list[str]] = []
    for line in lines:
        if not found or line[:1] not in ("", " ", "\t"):
            found.append([line])
        else:
            found[-1].append(line)
    return found


def cites_no_file(record: Sequence[str]) -> bool:
    """Whether the record's opener cites no file (``[(unspecified)]``, ``[PR description]``, ``[]``); a record whose
    opener has no citation at all reads as citing one, so it is never moved."""
    match = FINDING_CITATION_RE.match(record[0]) if record else None
    if match is None or SEVERITY_TOKEN_RE.match(match.group(1)):
        return False
    cited = match.group(1)[1:-1].strip(" `")
    path, colon, line = cited.rpartition(":")
    if colon and line.strip().isdigit():
        cited = path.strip(" `")
    return _NO_FILE_RE.fullmatch(cited) is not None


def unwrapped(statement: str) -> str:
    """*statement* without the code span ``agent-review.sh``'s ``_quoted`` wraps a finding description in: a run of
    backticks one longer than any inside, padded by one space when the content starts or ends with a backtick. A
    statement that is not one such span (a legacy unwrapped one, or prose between two spans) comes back stripped."""
    text = statement.strip()
    wrap = re.fullmatch(r"(`+)(.*)\1", text, re.DOTALL)
    if wrap is None or any(len(run) >= len(wrap.group(1)) for run in re.findall(r"`+", wrap.group(2))):
        return text
    inner = wrap.group(2)
    return inner[1:-1] if len(inner) > 1 and inner[0] == " " and inner[-1] == " " else inner


def quoted_claims(record: Sequence[str]) -> list[str]:
    """The record's quotes of at least :data:`MIN_CLAIM_CHARS` characters, whitespace collapsed, first seen first,
    read from its statement only (its fix proposal is the reviewer's text, never the description's), inside the
    renderer's code span (:func:`unwrapped`)."""
    text = "\n".join(record)
    match = FINDING_CITATION_RE.match(text)
    statement = unwrapped(statement_before_proposal(text[match.end():] if match else text))
    quotes = [_flat(found.group("q")) for pattern in _QUOTE_RES for found in pattern.finditer(statement)]
    return [quote for quote in dict.fromkeys(quotes) if len(quote) >= MIN_CLAIM_CHARS]


def removed_claims(record: Sequence[str], live: str, versions: Sequence[str]) -> tuple[list[str], str]:
    """The record's claims (quotes the description held in some version) when NONE is left in the live text, else
    ``[]`` and why it stays open: a claim still there, or no quote the description ever held."""
    now = _flat(live)
    earlier = [_flat(version) for version in versions]
    claims = [quote for quote in quoted_claims(record) if quote in now or any(quote in text for text in earlier)]
    still = [claim for claim in claims if claim in now]
    if still:
        return [], f"its claim {_code_span(still[0])} is still in the PR description"
    return claims, "" if claims else "it quotes no claim any version of the PR description held"


def description_versions(run_gh: GhRunner, repo: str, parent: int) -> tuple[str, list[str]]:
    """PR *parent*'s live description and every version its edit history holds (the newest 100 edits)."""
    owner, _slash, name = repo.partition("/")
    raw = run_gh(["api", "graphql", "-f", f"query={_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
                  "-F", f"number={parent}"])
    pull = json.loads(raw)["data"]["repository"]["pullRequest"]
    edits = pull.get("userContentEdits") if isinstance(pull, Mapping) else None
    nodes = edits.get("nodes") if isinstance(edits, Mapping) else None
    if not isinstance(pull, Mapping) or not isinstance(nodes, list) or not isinstance(pull.get("body"), str):
        raise ValueError(f"the description of {repo}#{parent} read as {raw[:160]!r}")  # a null body is no text read
    return str(pull["body"]), [str(node.get("diff") or "") for node in nodes if isinstance(node, Mapping)]


def _code_span(text: str) -> str:
    ticks = "`" * (max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def evidence_line(claims: Sequence[str]) -> str:
    """The line under a moved record: ``fixed in the description; removed claim: <claim>[, <claim>]``."""
    return f"  {EVIDENCE}; removed claim: " + ", ".join(_code_span(claim) for claim in claims)


def split_lines(lines: Sequence[str], live: str, versions: Sequence[str], *, where: str) -> list[str]:
    """*lines* with each no-file record whose claims are all gone moved under :data:`FIXED_HEADING` with its
    evidence line, the open records first in verdict order; *lines* unchanged when none moves or all would."""
    cut = records(lines)
    read = {at: removed_claims(record, live, versions) for at, record in enumerate(cut) if cites_no_file(record)}
    for at, (_claims, why) in read.items():
        if why:
            print(f"{where}: MEDIUM {at + 1} cites no file and stays an open original: {why}", file=sys.stderr)
    moved = {at: claims for at, (claims, _why) in read.items() if claims}
    if not moved:
        return list(lines)
    if len(moved) == len(cut):
        print(f"{where}: every MEDIUM is a description claim no longer in the PR description, but a section needs "
              "one open original to be read, so they are posted as open originals", file=sys.stderr)
        return list(lines)
    kept = [line for at, record in enumerate(cut) if at not in moved for line in record]
    fixed = [line for at, claims in moved.items() for line in ("", *cut[at], "", evidence_line(claims))]
    return [*kept, "", FIXED_HEADING, *fixed]


def checked_lines(run_gh: GhRunner, repo: str, parent: int, verdict: str) -> list[str]:
    """The finding lines of PR *parent*'s section: the verdict's MEDIUM records (``verdict_medium_record_lines``),
    through :func:`split_lines` against the live description. No gh call when no record cites no file."""
    lines = dtk.verdict_medium_record_lines(verdict)
    if not any(cites_no_file(record) for record in records(lines)):
        return lines
    where = f"description check of {repo}#{parent}"
    try:
        live, versions = description_versions(run_gh, repo, parent)
    except (OrchestrateDeferError, OSError, ValueError, LookupError, TypeError) as exc:
        print(f"{where}: the description cannot be read, so its description-only MEDIUMs stay open originals: "
              f"{exc}", file=sys.stderr)
        return lines
    return split_lines(lines, live, versions, where=where)
