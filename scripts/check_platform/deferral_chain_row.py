"""Row ``issues_deferral_chain``: how many times the findings of an open section were postponed one after the other.

A pull request postpones its findings to a SECTION of a theme list. The follow-up that repairs the section can postpone
its own findings, which gives a section whose parent is that follow-up, and so on. A section of an ordinary pull request
has depth 1, one of its follow-up depth 2. The review gate lets a follow-up of a follow-up postpone only from its third
review round (``MAX_FOLLOWUP_DEPTH``), so a section deeper than that constant is WARN: work that keeps moving on.

A follow-up names the sections it repairs on the ``Sections:`` line of its text; one that names a tracker of one parent
in its title is followed through that tracker. What names neither is an ordinary pull request. A chain that runs in a
circle, is longer than :data:`MAX_LEVELS`, or passes a text that cannot be read has no known depth: it is named, and the
row is then never a PASS.

GitHub reads: the open sections come from the drain's own reading. One GraphQL query per level and
:data:`NUMBERS_PER_QUERY` numbers, for the title and text of the parents: two or three in all with chains of depth 2.
What is kept for five minutes is each number's links, never its text.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Final

from check_platform.context import TTL_LIVE_SECONDS, Context
from check_platform.rows import MeasureError, Row, Status

if TYPE_CHECKING:
    from followup_drain.model import Reading
    from issue_flow.gh_read import GraphQL

ROW: Final = "issues_deferral_chain"
SECTION: Final = "issues"
COMMAND: Final = "python3 scripts/followup_drain plan"
MAX_LEVELS: Final = 6
NUMBERS_PER_QUERY: Final = 50
#: GitHub's words for a number that does not exist. A repository or a host it cannot resolve reads otherwise.
NO_SUCH_NUMBER: Final = "Could not resolve to an issue or pull request"
EVIDENCE_CAP: Final = 15
TARGET: Final = "no open section was postponed more often in a row than the review gate's `MAX_FOLLOWUP_DEPTH`"
ACTION: Final = "repair the sections named in one follow-up that postpones nothing, deepest first"
ACTION_UNREAD: Final = "read what each line names, and correct the `Sections:` line or the text it stops at"
_TITLE_LINK: Final = re.compile(r"^(?:Follow-up (?:LOW|MEDIUM|HIGH)s? from|Fix) #(\d+)\b", re.IGNORECASE)
#: One number: ``pull`` or ``issue``, the numbers it follows, and why they cannot be read (empty when they can).
Link = tuple[str, tuple[int, ...], str]
Links = Mapping[int, Link]


def links_of(number: int, node: Mapping[str, object] | None) -> Link:
    """What one issue or pull request follows, by the follow-ups' own grammar."""
    from _deferral_theme_close import declared_sections  # noqa: PLC0415 - scripts/
    from _deferral_theme_sections import ThemeSectionError, is_theme_tracker  # noqa: PLC0415
    from _deferral_tracker_grammar import per_parent_number  # noqa: PLC0415

    if node is None:
        return "", (), f"#{number} is no issue or pull request"
    title, body = str(node.get("title") or ""), str(node.get("body") or "")
    if node.get("__typename") != "PullRequest":
        if is_theme_tracker(title, body):
            return "issue", (), f"a follow-up names the whole theme list #{number}, not its sections"
        parent = per_parent_number(title)
        return "issue", () if parent is None else (parent,), ""
    try:
        named = declared_sections(body)
    except ThemeSectionError as exc:
        return "pull", (), f"#{number}: {' '.join(str(exc).split())}"
    titled = _TITLE_LINK.match(title)
    return "pull", tuple(sorted(named)) if named else (int(titled[1]),) if titled else (), ""


def _nodes(graphql: GraphQL, repo: str, numbers: Sequence[int]) -> dict[int, Mapping[str, object] | None]:
    """One query's numbers. GitHub fails a whole query over one number that does not exist, so such a query is asked
    again in halves until that number stands alone."""
    from issue_flow.gh_read import as_object, repo_vars  # noqa: PLC0415 - scripts/
    from issue_flow.model import IssueReadError  # noqa: PLC0415

    fields = " ".join(f"n{n}:issueOrPullRequest(number:{n}){{__typename ... on PullRequest{{title body}} "
                      "... on Issue{title body}}" for n in numbers)
    query = f"query($owner:String!,$name:String!){{repository(owner:$owner,name:$name){{{fields}}}}}"
    try:
        answer = as_object(graphql(query, repo_vars(repo)).get("repository"), "the parents of the sections")
    except (IssueReadError, MeasureError) as exc:
        if NO_SUCH_NUMBER not in str(exc):
            raise
        if len(numbers) == 1:
            return {numbers[0]: None}
        half = len(numbers) // 2
        return {**_nodes(graphql, repo, numbers[:half]), **_nodes(graphql, repo, numbers[half:])}
    return {n: as_object(answer.get(f"n{n}"), f"#{n}") for n in numbers}


def reader(ctx: Context) -> Callable[[Sequence[int]], Links]:
    """Numbers -> their links, through the board's counted reader; only the links are cached."""
    from check_platform.issue_flow_rows import _uncached_reader  # noqa: PLC0415 - the section's reader

    def read(numbers: Sequence[int]) -> Links:
        found: dict[int, Link] = {}
        for start in range(0, len(numbers), NUMBERS_PER_QUERY):
            batch = list(numbers[start:start + NUMBERS_PER_QUERY])
            kept = ctx.gh.remember(f"deferral-chain:v1:{ctx.repo}:{batch}", TTL_LIVE_SECONDS, lambda batch=batch: {
                str(n): links_of(n, node) for n, node in _nodes(_uncached_reader(ctx), ctx.repo, batch).items()})
            if not isinstance(kept, dict) or {int(n) for n in kept} != set(batch):
                raise MeasureError("gh api graphql", f"the cached links of {batch} are not whole")
            found |= {int(n): (str(kind), tuple(map(int, to)), str(why)) for n, (kind, to, why) in kept.items()}
        return found

    return read


def gather(parents: Iterable[int], read: Callable[[Sequence[int]], Links]) -> dict[int, Link]:
    """The links of *parents* and of all they follow, one read per level. A number already read is never read again, so
    a circle ends here, and :data:`MAX_LEVELS` ends the rest."""
    known: dict[int, Link] = {}
    level = sorted(set(parents))
    for _ in range(MAX_LEVELS):
        if not level:
            break
        known |= read(level)
        level = sorted({to for n in level for to in known[n][1]} - known.keys())
    return known


def followup_depth(number: int, known: Links, done: dict[tuple[int, int], int], above: tuple[int, ...] = ()) -> int:
    """0 for an ordinary pull request, else one more than the deepest thing it follows; a tracker of one parent adds
    nothing of its own. *done* keeps each answer with its level, so that another section's reads never carry a chain
    past :data:`MAX_LEVELS`. Raises ``ValueError`` naming why the depth is not known."""
    key = (number, len(above))
    if key in done:
        return done[key]
    if number in above:
        raise ValueError(f"the chain runs in a circle: {' -> '.join(f'#{n}' for n in (*above, number))}")
    if number not in known or len(above) >= MAX_LEVELS:
        raise ValueError(f"the chain is longer than the {MAX_LEVELS} levels read, at #{number}")
    kind, follows, why = known[number]
    if why:
        raise ValueError(why)
    if kind == "issue" and not follows:
        return -1  # an ordinary issue: a pull request that repairs one is no follow-up
    deepest = max((followup_depth(to, known, done, (*above, number)) for to in follows), default=-1)
    done[key] = deepest if kind == "issue" else deepest + 1
    return done[key]


def row(ctx: Context, reading: Reading, read: Callable[[Sequence[int]], Links] | None = None) -> Row:
    """The row over the open sections of *reading*; a test passes its own ``read``."""
    from _own_pr_review_state_followup import MAX_FOLLOWUP_DEPTH as limit  # noqa: PLC0415, N811 - scripts/

    if not reading.sections and not reading.unread:
        return Row(ROW, SECTION, Status.NA, "no open section in any theme list", TARGET)
    known = gather({section.parent for section in reading.sections}, read or reader(ctx))
    depths: list[tuple[int, str]] = []
    done: dict[tuple[int, int], int] = {}
    unread = [f"not read: {line}" for line in reading.unread]
    for section in reading.sections:
        name = f"#{section.tracker} section #{section.parent}"
        try:
            depths.append((1 + followup_depth(section.parent, known, done), name))
        except ValueError as exc:
            unread.append(f"depth not known: {name}: {exc}")
    deep = [f"postponed {depth} times: {name}" for depth, name in sorted(depths, reverse=True) if depth > limit]
    value = (f"{len(deep)} of {len(reading.sections)} open section(s) postponed more than {limit} times; deepest "
             f"{max((depth for depth, _ in depths), default=0)}, {len(unread)} not known"
             + (f"; {reading.per_parent} list(s) of one parent not counted" if reading.per_parent else ""))
    status = Status.WARN if deep else Status.UNMEASURED if unread else Status.PASS
    action = ACTION if deep else ACTION_UNREAD if unread else ""
    return Row(ROW, SECTION, status, value, TARGET, tuple([*deep, *unread][:EVIDENCE_CAP]), action)
