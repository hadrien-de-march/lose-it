"""``issues`` section: where the open issues come from, graded by the repository's own ``issue_flow`` declaration.

* ``issues_source_<id>``, one per source declared in ``.hstack.yaml``: its open issues against its cap, and any dedup
  key open twice. FAIL names them.
* ``issues_unregistered``: the open issues no declared source claims (a new alarm nobody registered). FAIL names them.
* ``issues_remaining_scope``: the tasks and findings open past ``remaining_scope_days`` whose comments do not say what
  is left to do. FAIL names them.

The ``backlog`` section grades each issue by the pull request on it; these rows grade the SOURCES, so no row repeats
another. The grades are ``python3 scripts/issue_flow board``'s own functions, so the two cannot disagree.

Without an ``issue_flow`` block the section is one NA row and reads nothing. A failed or partial read turns the rows
that need it UNKNOWN, each naming the cause, never PASS.

GitHub reads: one GraphQL page per 100 open issues, one GraphQL query per 10 issues the scope rule binds, both through
the board's counted reader. REST only when a theme holds a duplicated key (is the older tracker sealed?), within an
allowance of :data:`SEAL_REST_CALLS` calls a run.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import nullcontext
from functools import partial
from typing import TYPE_CHECKING, Final

from check_platform.api_budget import budget_of
from check_platform.context import TTL_LIVE_SECONDS, TTL_SETTLED_SECONDS, Context, as_list
from check_platform.rows import MeasureError, Row, Status, unknown_row

if TYPE_CHECKING:
    from issue_flow.config import Settings
    from issue_flow.flow import BoardRow
    from issue_flow.gh_read import GraphQL
    from issue_flow.model import Issue, Source

SECTION: Final = "issues"
REGISTRY_ROW: Final = "issue_flow_registry"
SOURCE_ROW: Final = "issues_source_"
UNREGISTERED_ROW: Final = "issues_unregistered"
SCOPE_ROW: Final = "issues_remaining_scope"
CONFIG_NAME: Final = ".hstack.yaml"
BLOCK: Final = "issue_flow"
COMMAND: Final = "python3 scripts/issue_flow board"
SEAL_REST_CALLS: Final = 3
#: Below any age, so a read with it goes to GitHub and replaces the cached answer.
REREAD_TTL_SECONDS: Final = -1.0
EVIDENCE_CAP: Final = 15
TARGET_REGISTRY: Final = f"{CONFIG_NAME} declares every source that opens issues (`{BLOCK}`), or none"
TARGET_UNREGISTERED: Final = f"every open issue is claimed by a source declared in `{BLOCK}.sources`"
ACTION_UNREGISTERED: Final = (f"declare each issue's source in `{BLOCK}.sources` of {CONFIG_NAME} (what opens it, "
                              "how it matches, its cap, how it closes), or close the issue with its reason")
ACTION_SCOPE: Final = ("post one comment on each issue: a line `Remaining scope`, then numbered items that each name "
                       "their PR (`#N`, or `planned PR`); when nothing is left, a line `Resolution evidence` naming the "
                       "merged PR and its SHA")
Target = tuple[str, str]


def source_row_id(source: Source) -> str:
    """``issues_source_alarm_main_red``: an id holds no underscore, so two sources never share a row."""
    return SOURCE_ROW + source.id.replace("-", "_")


def _source_target(source: Source) -> str:
    cap = "no cap is ruled" if source.cap is None else f"at most {source.cap} open"
    keys = "" if source.dedup is None else "one open issue per dedup key; "
    return f"{keys}{cap} ({source.basis}); closes by {source.close.value}: {source.condition}"


def _scope_target(settings: Settings) -> str:
    return (f"every task and finding open over {settings.remaining_scope_days} days carries a comment stating its "
            "remaining scope, each item with its PR, or its resolution evidence")


def _settings(ctx: Context) -> Settings | None:
    """What the repository declares; ``None`` without the block, decided without PyYAML or the issue flow package."""
    path = ctx.repo_root / CONFIG_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    if BLOCK not in text:
        return None
    from issue_flow import config  # noqa: PLC0415 - scripts/, only in a repository that declares the block

    return config.parse(str(path), config.read(path))


def _named(exc: Exception) -> Exception:
    """An issue flow error as the board's :class:`MeasureError`, so the row's action is the command that shows it."""
    if isinstance(exc, ImportError):
        return MeasureError(COMMAND, f"{exc}: `{BLOCK}` is declared, but scripts/issue_flow is not usable here")
    try:
        from issue_flow.config import IssueFlowConfigError  # noqa: PLC0415
        from issue_flow.model import IssueReadError  # noqa: PLC0415
    except ImportError:  # the config file itself could not be read, in a repository without the package
        return exc
    return MeasureError(COMMAND, str(exc)) if isinstance(exc, (IssueReadError, IssueFlowConfigError)) else exc


def _rows(targets: Sequence[Target], build: Callable[[], list[Row]]) -> list[Row]:
    """What ``build`` graded; on ANY failure each of ``targets`` is UNKNOWN naming the cause."""
    try:
        return build()
    except Exception as exc:  # noqa: BLE001 - reported loudly: one UNKNOWN row per target, never PASS
        cause = _named(exc)
        return [unknown_row(row_id, SECTION, target, cause) for row_id, target in targets]


def _listing_reader(ctx: Context) -> GraphQL:
    """The issue flow's reader over the board's counted and cached one. A query asked AGAIN is the listing being read
    again because it came back short: the cache would repeat the short answer, so no cached answer is fresh enough
    for it, and GitHub's new answer takes the short one's place for the next run. An answer is checked BEFORE it is
    kept: one that carries errors is never cached, so the run after it asks again."""
    from issue_flow.gh_read import as_object, data_of  # noqa: PLC0415

    asked: set[str] = set()

    def graphql(query: str, variables: dict[str, str]) -> dict[str, object]:
        key = _key("listing", [query, sorted(variables.items())])
        ttl = REREAD_TTL_SECONDS if key in asked else TTL_LIVE_SECONDS
        asked.add(key)
        found = ctx.gh.remember(key, ttl, lambda: data_of(ctx.gh.graphql_uncached(query, variables)))
        return as_object(found, "the cached issue listing")

    return graphql


def _uncached_reader(ctx: Context) -> GraphQL:
    """For comment threads: the caller caches what it concluded from them, not the threads."""
    from issue_flow.gh_read import data_of  # noqa: PLC0415

    return lambda query, variables: data_of(ctx.gh.graphql_uncached(query, variables))


def _key(name: str, facts: Iterable[object]) -> str:
    return f"{BLOCK}:{name}:{hashlib.sha256(json.dumps(list(facts)).encode()).hexdigest()[:16]}"


def _permission_reader(ctx: Context) -> Callable[[str], str]:
    """``login`` -> its permission on the repository, one cached REST call each; the Actions bot needs none."""
    from _deferral_theme_sections import ACTIONS_BOT_LOGINS  # noqa: PLC0415

    def permission(login: str) -> str:
        if login in ACTIONS_BOT_LOGINS:
            return "write"
        path = f"repos/{ctx.repo}/collaborators/{login}/permission"
        answer = ctx.gh.json(path, jq="{permission: .permission}", ttl=TTL_SETTLED_SECONDS)
        found = answer.get("permission") if isinstance(answer, dict) else None
        if not isinstance(found, str):
            raise MeasureError(f"gh api {path}", f"no permission in {answer!r}"[:300])
        return found

    return permission


def _sealed(ctx: Context, sources: tuple[Source, ...], open_now: list[Issue]) -> frozenset[int]:
    """The sealed theme trackers among the duplicated keys; no duplicated key, no read."""
    from issue_flow import flow, theme_seals  # noqa: PLC0415

    twins = flow.board_twins(open_now, sources)
    if not twins:
        return frozenset()

    def read() -> object:
        budget = budget_of(ctx.gh)
        with budget.allowance("core", SEAL_REST_CALLS, "issues section") if budget else nullcontext():
            return sorted(theme_seals.sealed_trackers(
                ctx.repo, open_now, sources, _uncached_reader(ctx), permission_for=_permission_reader(ctx),
                run_gh=lambda args: ctx.gh._call(list(args))))  # noqa: SLF001 - the board's counted runner

    # Any change of the open issues, a new comment included, is another question.
    facts = [(issue.number, issue.comment_count) for issue in open_now]
    found = ctx.gh.remember(_key("sealed", facts), TTL_LIVE_SECONDS, read)
    if not isinstance(found, list) or not all(isinstance(number, int) for number in found):
        raise MeasureError(COMMAND, f"the cached sealed trackers are {found!r}, not a list of numbers"[:300])
    return frozenset(found)


def _source_action(row: BoardRow) -> str:
    source, steps = row.source, []
    if row.duplicates:
        openers = ", ".join(source.openers) or "what files them"
        steps.append("keep the oldest issue of each duplicated key, fold the newer ones into it, then fix the dedup of "
                     f"{openers} so the key is not filed twice")
    if source.cap is not None and row.open_now > source.cap:
        steps.append(f"{source.owner}: bring it back to {source.cap} open, oldest first; one closes when "
                     f"{source.condition}")
    return "; ".join(steps)


def _source_row(row: BoardRow) -> Row:
    source = row.source
    cap = "no cap" if source.cap is None else f"cap {source.cap}"
    oldest = "" if row.oldest_days is None else f", oldest {row.oldest_days:.1f} d"
    value = f"{row.open_now} open ({cap}){oldest}; owner: {source.owner}"
    failures = tuple(row.failures)
    return Row(source_row_id(source), SECTION, Status.FAIL if failures else Status.PASS, value, _source_target(source),
               failures[:EVIDENCE_CAP], _source_action(row))


def _source_rows(ctx: Context, sources: tuple[Source, ...], open_now: list[Issue]) -> list[Row]:
    from issue_flow import flow  # noqa: PLC0415

    return [_source_row(row) for row in flow.board_rows(open_now, sources, ctx.now, _sealed(ctx, sources, open_now))]


def _unregistered_row(strays: Sequence[Issue]) -> Row:
    value = f"{len(strays)} open issue(s) no declared source claims"
    if not strays:
        return Row(UNREGISTERED_ROW, SECTION, Status.PASS, value, TARGET_UNREGISTERED)
    evidence = tuple(f"#{issue.number} {issue.title[:70]}" for issue in strays[:EVIDENCE_CAP])
    return Row(UNREGISTERED_ROW, SECTION, Status.FAIL, value, TARGET_UNREGISTERED, evidence, ACTION_UNREGISTERED)


def _scope_problems(ctx: Context, settings: Settings, open_now: list[Issue]) -> tuple[int, list[Mapping[str, object]]]:
    """How many issues the rule binds, and the ones that do not state their scope (the comments are not cached)."""
    from issue_flow import scope  # noqa: PLC0415

    bound = scope.bound(open_now, settings.sources, ctx.now, settings.remaining_scope_days)
    if not bound:
        return 0, []

    def read() -> object:
        return [{"number": found.issue.number, "source": found.source.id, "problem": found.problem}
                for found in scope.measure(ctx.repo, bound, _uncached_reader(ctx), ctx.now) if found.problem]

    facts = [(issue.number, issue.comment_count, source.id) for issue, source in bound]
    found = ctx.gh.remember(_key("remaining-scope", facts), TTL_LIVE_SECONDS, read)
    return len(bound), list(as_list(found, "issues without a remaining scope"))


def _scope_row(ctx: Context, settings: Settings, open_now: list[Issue]) -> Row:
    bound, missing = _scope_problems(ctx, settings, open_now)
    value = (f"{len(missing)} of {bound} task(s) and finding(s) open over {settings.remaining_scope_days} days state "
             "no remaining scope")
    if not missing:
        return Row(SCOPE_ROW, SECTION, Status.PASS, value, _scope_target(settings))
    evidence = tuple(f"#{row['number']} (`{row['source']}`): {row['problem']}" for row in missing[:EVIDENCE_CAP])
    return Row(SCOPE_ROW, SECTION, Status.FAIL, value, _scope_target(settings), evidence, ACTION_SCOPE)


def _graded(ctx: Context, settings: Settings, source_targets: Sequence[Target]) -> list[Row]:
    """The rows of one listing; a later read that fails takes down only the rows that need it."""
    from issue_flow import flow, gh_read  # noqa: PLC0415

    open_now = gh_read.open_issues(ctx.repo, _listing_reader(ctx))
    return [*_rows(source_targets, partial(_source_rows, ctx, settings.sources, open_now)),
            _unregistered_row(flow.unregistered(open_now, settings.sources)),
            *_rows([(SCOPE_ROW, _scope_target(settings))], lambda: [_scope_row(ctx, settings, open_now)])]


def collect(ctx: Context) -> list[Row]:
    """The section's rows; see the module docstring for what each failure does."""
    try:
        settings = _settings(ctx)
    except Exception as exc:  # noqa: BLE001 - reported loudly as an UNKNOWN row, never as "not declared"
        return [unknown_row(REGISTRY_ROW, SECTION, TARGET_REGISTRY, _named(exc))]
    if settings is None:
        return [Row(REGISTRY_ROW, SECTION, Status.NA, f"{CONFIG_NAME} declares no `{BLOCK}` block: nothing was read",
                    TARGET_REGISTRY)]
    sources = [(source_row_id(source), _source_target(source)) for source in settings.sources]
    others = [(UNREGISTERED_ROW, TARGET_UNREGISTERED), (SCOPE_ROW, _scope_target(settings))]
    return _rows([*sources, *others], lambda: _graded(ctx, settings, sources))
