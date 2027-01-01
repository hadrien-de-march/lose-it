"""``consumers`` section: is each consumer on hstack's newest release, and has it centralized its code?

OPERATOR REQUEST 2026-11-15 ~10:45 Paris (hstack#4383): hstack's board checks that each consumer is up to date (one
WARN each) and warns once for the innovations of a consumer that are not centralized; extended ~10:50 Paris: a
consumer's own board carries the two checks too, for itself only (is it up to date, and what it has not pushed to
hstack).

Two rows per repository graded, ``consumer_up_to_date/<name>`` and ``consumer_innovations/<name>``:

* LIST mode (``check_platform.consumers`` is set, hstack's own board): one pair per listed consumer. The pin is
  one GitHub contents read of its ``.hstack.yaml``; the census reads its local checkout's ``origin/main``.
* SELF mode (no list, every other board): one pair about this repository, read from its own checkout, against
  the TRUSTED hstack source the sync uses: ``$HSTACK_TRUSTED_SOURCE``, else the ``hstack`` checkout under ``repos`` of
  ``$HSTACK_MANAGED_ROOT``, else the same under ``~/.hstack``. With no trusted source both rows are UNKNOWN (exit 2)
  and name every path tried. A working-tree pin behind the newest tag also reads the pin at the checkout's own
  ``origin/main`` (git, no GitHub call): a newer one means the sync landed and the action is a pull, never a second
  sync (:func:`landed_pin`). The innovations are counted there and never graded (NA): the WARN is hstack's own
  board's, whose maintainers can centralize them (operator, 2026-11-24, on the reference consumer's board).

OPERATOR ruling 2026-11-15 on hstack#4381 (UNKNOWN exits 2): a failed read never looks green. Every read failure
here is UNKNOWN (hstack#4393, #4401): no trusted source, no ``origin/main`` in it (no silent fall back to the newest
tag), an unset checkout variable or a missing checkout path, a failed retired-file check. Only a consumer LISTED with
no ``checkout`` is UNMEASURED: that is a declaration, not a failed read. So is ``adopted: false``, a consumer listed
before its adoption PR merges (:func:`_not_adopted`): its pin read answering 404 and its census are UNMEASURED, and a
pin found turns the row WARN, so the declaration cannot outlive the adoption unseen. A trusted source not fetched for
more than ``check_platform.trusted_source_max_age_hours`` (24) makes the rows WARN, naming the fetch age.

The census method is in ``consumer_census.py``; its answer is cached 24 h per consumer and hstack commit. Files
hstack once shipped and no longer does (RETIRED canonical files, hstack#4385) are no innovation: the pin row names
them, and a consumer that still carries any is not up to date.
"""

from __future__ import annotations

import base64
import os
import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from shlex import quote
from typing import NamedTuple

from check_platform import consumer_census as census
from check_platform.config import Consumer
from check_platform.consumer_census import (
    Census,
    Hstack,
    NotFound,
    NotMeasurable,
    Source,
    Version,
    read_hstack,
    trusted_hstack,
)
from check_platform.context import TTL_LIVE_SECONDS, Context, expand, guarded
from check_platform.owner_reader import owner_json, owner_runner
from check_platform.rows import BOARD_COMMAND, VALUE_CHARS, GitHubNotFound, MeasureError, Row, Status

SECTION = "consumers"
PLACE = 10
UP_ROW = "consumer_up_to_date"
INNOVATION_ROW = "consumer_innovations"
UP_TARGET = "the pin equals hstack's newest release tag"
INNOVATION_TARGET = "0 functions in owned files whose name hstack lacks (centralized in hstack)"
OWN_INNOVATION_TARGET = "no grade here: functions in owned files whose name hstack lacks, graded on hstack's own board"
TTL_CENSUS_SECONDS = 24 * 3600
RETIRED_NAMED = 10
#: A ``checkout`` naming an environment variable, not a path; --print-schedule carries it into the launchd agent.
CHECKOUT_VARIABLE = re.compile(r"[A-Z][A-Z0-9_]*")
_PIN = re.compile(r"^hstack_version:\s*[\"']?v?(\d+)\.(\d+)\.(\d+)", re.MULTILINE)


def parse_pin(text: str, where: str) -> Version:
    match = _PIN.search(text)
    if match is None:
        raise MeasureError(f"read hstack_version of {where}", "no `hstack_version: <major>.<minor>.<patch>` line")
    return tuple(int(n) for n in match.groups())


def contents_answer(ctx: Context, repo: str) -> object:
    """The ``.hstack.yaml`` contents answer: through the board's reader, or as the owner's own account."""
    path, jq = f"repos/{repo}/contents/.hstack.yaml", "{content: .content, encoding: .encoding}"
    return owner_json(ctx, path, jq=jq, ttl=TTL_LIVE_SECONDS,
                      runner=owner_runner(ctx.repo.split("/", 1)[0], repo))


def settings_text(ctx: Context, repo: str) -> str:
    """The text of the consumer's ``.hstack.yaml`` on its default branch: ONE counted contents read, cached."""
    answer = contents_answer(ctx, repo)
    if not isinstance(answer, dict) or answer.get("encoding") != "base64" or not isinstance(answer.get("content"), str):
        raise MeasureError(f"gh api repos/{repo}/contents/.hstack.yaml", f"expected base64 content, got {answer!r}")
    return base64.b64decode(answer["content"]).decode("utf-8", "replace")


def github_pin(ctx: Context, repo: str) -> Version:
    return parse_pin(settings_text(ctx, repo), f"{repo}:.hstack.yaml")


def local_pin(repo_root: Path) -> Version:
    path = repo_root / census.HSTACK_YAML
    try:
        return parse_pin(path.read_text(encoding="utf-8"), str(path))
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


class Landed(NamedTuple):
    """A newer pin than the working tree's, already on the checkout's own ``origin/main``: the sync landed."""

    pin: Version
    root: Path


def landed_pin(repo_root: Path, pin: Version, newest: Version) -> Landed | None:
    """The pin at ``repo_root``'s ``origin/main`` when the working tree's ``pin`` is behind ``newest`` and that one is
    newer. A checkout not pulled since its sync merged reads the OLD pin, and the sync action it would get opens a
    second sync from a stale checkout. Read only when behind; a failed read raises (UNKNOWN naming the ref)."""
    if pin >= newest:
        return None
    ref = f"origin/main:{census.HSTACK_YAML}"
    landed = parse_pin(census.git_text(repo_root, "show", ref), f"{repo_root} {ref}")
    return Landed(landed, repo_root) if landed > pin else None


def retired_note(retired: tuple[str, ...]) -> tuple[str, tuple[str, ...], str]:
    """The pin row's part about retired hstack files: value text, the first ``RETIRED_NAMED`` named, the action."""
    shown = retired[:RETIRED_NAMED]
    text = f"{len(retired)} retired hstack file{'s' * (len(retired) != 1)} still present (first {len(shown)} named)"
    return text, tuple(shown), f"remove them (`git rm {' '.join(shown)}`): hstack no longer ships them"


def kept_parts(retired: tuple[str, ...], kept: tuple[str, ...]) -> tuple[tuple[str, ...], list[str], list[str]]:
    """``retired`` less the ``kept_retired`` declaration (hstack#4452): (still reported, value notes, actions).

    A declared path the consumer still carries is named, never counted as a file to remove. A declared path that
    is not a retired file present here is a STALE declaration, named with an action, so it can never hide one. A
    ``.local.`` file needs no declaration, and one that names it is not stale (:func:`census.is_own_extension`)."""
    declared = [path for path in retired if path in kept]
    stale = [path for path in kept if path not in retired and not census.is_own_extension(path)]
    notes: list[str] = []
    actions: list[str] = []
    if declared:
        notes.append(f"{len(declared)} kept by declaration (`kept_retired`): {', '.join(declared[:RETIRED_NAMED])}")
    if stale:
        notes.append(f"`kept_retired` names {len(stale)} path(s) that are not a retired file here: "
                     f"{', '.join(stale[:RETIRED_NAMED])}")
        actions.append("drop those entries from `kept_retired`")
    return tuple(path for path in retired if path not in kept), notes, actions


def pull_span(root: Path) -> str:
    """``git pull`` of ``root`` from origin main, the ref whose pin was read whatever the upstream, as ONE Markdown code
    span: fenced by a backtick run longer than any in it, and a CR or LF path sent as octal bytes, since a span renders
    a line break as a space (the ``.`` keeps a trailing newline through ``$(...)``) (hstack#4909)."""
    path, pull = str(root), "pull --ff-only origin refs/heads/main"  # qualified: a remote TAG named main never wins
    command = f"git -C {quote(path)} {pull}"
    if "\n" in path or "\r" in path:
        encoded = "".join(f"\\0{byte:03o}" for byte in os.fsencode(path))
        command = f"checkout=$(printf '%b.' '{encoded}') && git -C \"${{checkout%.}}\" {pull}"
    fence = "`" * (1 + max(map(len, re.findall("`+", command)), default=0))
    return f"{fence}{command}{fence}"


def pin_part(name: str, pin: Version, hstack: Hstack, landed: Landed | None = None) -> tuple[str, str | None]:
    """The pin's own sentence and, when it is behind the newest tag, the action to take: a pull first when the
    checkout's ``origin/main`` already carries a newer pin (``landed``), and a sync only while that one is behind."""
    shown = ".".join(map(str, pin))
    if pin > hstack.newest:
        raise MeasureError(f"compare {name} pin {shown}",
                           f"newer than hstack's newest known tag {hstack.newest_tag}: fetch the hstack tags")
    behind = sum(1 for version in hstack.versions if version > pin)
    if not behind:
        return f"pin {shown} is hstack's newest release {hstack.newest_tag}", None
    text = f"pin {shown} is {behind} release{'s' * (behind != 1)} behind hstack's newest {hstack.newest_tag}"
    sync = f"run `hstack sync` in {name} to {hstack.newest_tag[1:]} and merge the sync PR"
    if landed is None:
        return text, sync
    on_origin = f"its origin/main already pins {'.'.join(map(str, landed.pin))}"
    pull = f"pull this checkout, {on_origin}: {pull_span(landed.root)}"
    return f"{text}; {on_origin}", pull if landed.pin >= hstack.newest else f"{pull}; then {sync}"


def up_to_date_row(name: str, pin: Version, hstack: Hstack, retired: tuple[str, ...] = (),
                   skipped: str | None = None, failed: str | None = None, kept: tuple[str, ...] = (),
                   landed: Landed | None = None) -> Row:
    """The pin row: behind the newest tag, or carrying retired hstack files, is a WARN. ``skipped``: the retired-file
    check was declared out (no ``checkout``), said in the VALUE so every output shape shows the answer is partial; the
    pin grade stands. ``failed``: the check could not be READ, so the row is UNKNOWN naming the cause (hstack#4393):
    the target's "no retired file" was not read, and a failed read never looks green. ``kept``: the consumer's
    ``kept_retired`` declaration, applied only when the check ran (:func:`kept_parts`). ``landed``: self mode's
    newer pin on the checkout's ``origin/main`` (:func:`landed_pin`)."""
    text, action = pin_part(name, pin, hstack, landed)
    parts, actions = [text], [action] if action else []
    if skipped:
        parts.append(f"retired-file check not run: {skipped}")
    if failed:
        parts.append(f"retired-file check FAILED, so the row is UNKNOWN: {failed}")
        actions.append(f"fix the read named in the value, then rerun {BOARD_COMMAND} --section consumers")
    elif not skipped:
        retired, kept_notes, kept_actions = kept_parts(retired, kept)
        parts.extend(kept_notes)
        actions.extend(kept_actions)
    evidence: tuple[str, ...] = ()
    if retired:
        note, evidence, retired_action = retired_note(retired)
        parts.append(note)
        actions.append(retired_action)
    status = Status.UNKNOWN if failed else Status.WARN if actions else Status.PASS
    return Row(f"{UP_ROW}/{name}", SECTION, status, "; ".join(parts)[:VALUE_CHARS], UP_TARGET, evidence,
               "; then ".join(actions))


def staled(row: Row, hstack: Hstack) -> Row:
    """``row`` read against a stale hstack source: a PASS becomes a WARN, any grade keeps its own and names the age
    and the fetch to run (hstack#4393). The note leads the value, so the 400-character cut never drops it."""
    note = hstack.stale_note
    if note is None:
        return row
    status = Status.WARN if row.status is Status.PASS else row.status
    action = "; then ".join(part for part in (row.action, hstack.stale_action) if part)
    return replace(row, status=status, value=f"{note}; {row.value}"[:VALUE_CHARS], action=action)


def with_retired(load: Callable[[], Census]) -> tuple[tuple[str, ...], str | None, str | None]:
    """The retired files of a consumer, why the check was declared out (``NotMeasurable``), or why it FAILED
    (a ``MeasureError``: the cause first, so a long command never cuts it off the row)."""
    try:
        return load().retired, None, None
    except NotMeasurable as exc:
        return (), str(exc)[:200], None
    except MeasureError as exc:
        return (), None, f"{exc.detail[:200]} (from `{exc.command[:160]}`)"


def checkout_path(consumer: Consumer, home: Path) -> Path:
    """The consumer's local checkout: an environment variable's value, or the path as written."""
    where = consumer.checkout
    if not where:
        raise NotMeasurable(f"no checkout is configured for {consumer.repo}",
                            "set `checkout:` for it under check_platform.consumers in the base .hstack.yaml")
    if CHECKOUT_VARIABLE.fullmatch(where):
        where = os.environ.get(where, "")
        if not where:
            raise MeasureError(f"locate the {consumer.repo} checkout",
                               f"${consumer.checkout} is not set, so {consumer.repo} has no checkout here; "
                               f"export {consumer.checkout} as the path of the {consumer.repo} checkout")
    path = expand(where, home)
    if not path.is_dir():
        raise MeasureError(f"locate the {consumer.repo} checkout",
                           f"checkout {path} of {consumer.repo} does not exist; clone {consumer.repo} to {path} "
                           f"or correct its `checkout:`")
    return path


def fetched_age(root: Path, now_seconds: float) -> str:
    hours = census.fetch_hours(root, now_seconds)
    if hours is None:
        return "never fetched"
    return f"fetched {hours:.0f} h ago" if hours >= 1 else "fetched under 1 h ago"


def cached_census(ctx: Context, repo: str, consumer: Source, hstack: Hstack, left_out: tuple[str, ...]) -> Census:
    """The census of ``consumer`` against ``hstack``, cached 24 h per consumer and hstack commit (it takes minutes on
    a big repository). The hstack path history it needs is cached per hstack commit, beside it."""
    sha = hstack.source.sha
    history = census.parse_history(ctx.gh.remember(f"shipped:{sha}", TTL_CENSUS_SECONDS,
                                                   lambda: census.shipped_history(hstack.source)))
    key = f"census:{repo}|{consumer.sha}|{sha}|{'|'.join(left_out)}|{'|'.join(ctx.board.innovation_globs)}"
    return census.parse_census(ctx.gh.remember(
        key, TTL_CENSUS_SECONDS, lambda: census.census(consumer, hstack.source, ctx.board.innovation_globs,
                                                        left_out, history)))


def innovation_row(name: str, found: Census, consumer: Source, hstack: Hstack, age: str) -> Row:
    """The census row, from a census already read."""
    novel = found.novel
    basis = f"{consumer.sha[:9]} read by git, {age}; hstack {hstack.ref} {hstack.source.sha[:9]}"
    row_id = f"{INNOVATION_ROW}/{name}"
    if not novel:
        return Row(row_id, SECTION, Status.PASS,
                   f"0 functions absent from hstack in {found.owned} owned files ({basis})", INNOVATION_TARGET)
    count = sum(len(names) for names in novel.values())
    value = f"{count} functions in {len(novel)} of {found.owned} owned files are absent from hstack ({basis})"
    top = tuple(f"{path}: {n} ({', '.join(novel[path][:6])}{', ...' if n > 6 else ''})"
                for path, n in census.top_files(novel))
    return Row(row_id, SECTION, Status.WARN, value[:VALUE_CHARS], INNOVATION_TARGET, top,
               f"for each listed file, centralize its functions in hstack (an hstack PR) or, if it is domain code, "
               f"add its glob to `innovation_exclude` ({name})")


def graded(row_id: str, target: str, build: Callable[[], Row]) -> Callable[[], Row]:
    """A row builder whose declared non-measurement is UNMEASURED and whose missing source is UNKNOWN naming every
    place tried; any other failure is ``guarded``'s UNKNOWN."""

    def run() -> Row:
        try:
            return build()
        except NotMeasurable as exc:
            return Row(row_id, SECTION, Status.UNMEASURED, str(exc)[:VALUE_CHARS], target, exc.proof, exc.action)
        except NotFound as exc:
            value = f"measurer failed: {exc.detail}"[:VALUE_CHARS]
            return Row(row_id, SECTION, Status.UNKNOWN, value, target, exc.proof, exc.action)

    return run


def _pair(name: str, up: Callable[[], Row], innovations: Callable[[], Row]) -> list[Row]:
    return [
        *guarded(f"{UP_ROW}/{name}", SECTION, UP_TARGET, graded(f"{UP_ROW}/{name}", UP_TARGET, up)),
        *guarded(f"{INNOVATION_ROW}/{name}", SECTION, INNOVATION_TARGET,
                 graded(f"{INNOVATION_ROW}/{name}", INNOVATION_TARGET, innovations)),
    ]


NOT_ADOPTED_ACTION = "drop `adopted: false` from its check_platform.consumers entry once its adoption PR merges"


def _not_adopted(ctx: Context, consumer: Consumer, name: str) -> list[Row]:
    """The pair of a consumer declared ``adopted: false``: nothing to grade yet, so UNMEASURED. The pin is still read
    once: a 404 (no ``.hstack.yaml``, or an empty repository) is the expected answer; any other failed read stays
    UNKNOWN; a pin found means the adoption landed and the declaration is stale, a WARN naming the pin."""
    pending = f"{consumer.repo} has not adopted hstack yet (`adopted: false`)"

    def up() -> Row:
        try:
            pin = github_pin(ctx, consumer.repo)
        except GitHubNotFound as exc:
            raise NotMeasurable(f"{pending}: no pin to grade ({exc.detail[:160]})", NOT_ADOPTED_ACTION) from exc
        return Row(f"{UP_ROW}/{name}", SECTION, Status.WARN,
                   f"{consumer.repo} pins {'.'.join(map(str, pin))} but is still declared `adopted: false`",
                   UP_TARGET, (), f"{NOT_ADOPTED_ACTION}, then rerun {BOARD_COMMAND} --section consumers")

    def innovations() -> Row:
        raise NotMeasurable(f"{pending}: no census before its adoption", NOT_ADOPTED_ACTION)

    return _pair(name, up, innovations)


def _listed(ctx: Context, consumer: Consumer, hstack: Callable[[], Hstack]) -> list[Row]:
    name = consumer.repo.rsplit("/", 1)[-1]
    if not consumer.adopted:
        return _not_adopted(ctx, consumer, name)
    left_out = (*ctx.board.innovation_exclude, *consumer.innovation_exclude)

    def load() -> tuple[Census, Source, Hstack, str]:
        root = checkout_path(consumer, ctx.home)
        source, newest = Source(root, census.resolve(root, "origin/main")), hstack()
        return cached_census(ctx, consumer.repo, source, newest, left_out), source, newest, fetched_age(
            root, ctx.now.timestamp())

    def up() -> Row:
        pin, newest = github_pin(ctx, consumer.repo), hstack()
        retired, skipped, failed = with_retired(lambda: load()[0])
        return staled(up_to_date_row(name, pin, newest, retired, skipped, failed, consumer.kept_retired), newest)

    def innovations() -> Row:
        found, source, newest, age = load()
        return staled(innovation_row(name, found, source, newest, age), newest)

    return _pair(name, up, innovations)


def _self(ctx: Context) -> list[Row]:
    name = ctx.repo.rsplit("/", 1)[-1]
    now, limit = ctx.now.timestamp(), ctx.board.trusted_source_max_age_hours

    def load() -> tuple[Census, Source, Hstack]:
        source = Source(ctx.repo_root, census.resolve(ctx.repo_root, "HEAD"))
        newest = trusted_hstack(ctx.home, now, limit)
        return cached_census(ctx, ctx.repo, source, newest, ctx.board.innovation_exclude), source, newest

    def up() -> Row:
        pin, newest = local_pin(ctx.repo_root), trusted_hstack(ctx.home, now, limit)
        landed = landed_pin(ctx.repo_root, pin, newest.newest)
        retired, skipped, failed = with_retired(lambda: load()[0])
        return staled(up_to_date_row(name, pin, newest, retired, skipped, failed, ctx.board.kept_retired, landed),
                      newest)

    def innovations() -> Row:
        found, source, newest = load()
        row = innovation_row(name, found, source, newest, "its own HEAD")
        return staled(replace(row, status=Status.NA, target=OWN_INNOVATION_TARGET), newest)

    return _pair(name, up, innovations)


def collect(ctx: Context) -> list[Row]:
    if not ctx.board.consumers:
        return _self(ctx)

    def hstack() -> Hstack:
        # Re-run per row, so a failure names every row it breaks.
        return read_hstack(ctx.repo_root, ctx.now.timestamp(), ctx.board.trusted_source_max_age_hours)

    return [row for consumer in ctx.board.consumers for row in _listed(ctx, consumer, hstack)]
