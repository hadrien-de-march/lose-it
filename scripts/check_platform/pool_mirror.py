"""Section ``ci``: does the universal pool's image carry the newest hstack release tag (hstack#4711)?

A consumer's ``managed-drift-guard`` on a pool box verifies its pinned hstack tag against the mirror baked into the
pool image (``hstack_pool_mirror.py``, in the linux-runners ``scripts`` directory). A tag released after the image
was built is not in it, so every sync PR to that tag fails its guard on the pool, naming the tag, until the image is
rebuilt. The scaler host's stage command (``hstack_pool_mirror_stage.py``, beside it) stages each new tag and records,
in its stamp, the newest release tag of the trusted checkout and the tag the pool image carries. This row grades that
stamp:

* NA: ``linux_runners.pool_mirror.enabled`` is off, so the board config has no ``pool_mirror_stamp``;
* PASS: the pool image carries the newest release tag;
* FAIL: it carries an older tag, or no mirror yet; the value names both tags. Also FAIL (hstack#5077) when the
  stamp records a failed attempt at the newest tag (the tag, the UTC time, the error), and when its image record
  is malformed (the stamp path and the bad value): neither is ever read as "no mirror" or as NA. Also FAIL
  (hstack#5127) when a recorded tag is not a plain release-tag word, naming it, so no action prints a broken command;
* UNMEASURED: no stamp yet, or one last written over ``STALE_SECONDS`` ago (its newest tag is no longer a reading);
* UNKNOWN: the stamp cannot be read (the row names it).

While ``linux_runners.pool_mirror.build_image`` is on, the board config also names the image builder's record
(``pool_mirror_image_record``, hstack#4711 row 5), which the scaler tick's build of each new stage writes. While the
pool image does not carry the newest tag and the record is about that tag: a ``failed`` record FAILs naming its step
and error, with the build command to rerun once that is fixed; a ``running`` one WARNs while it is younger than
``BUILD_BOUND_SECONDS``, and FAILs past it (the build was killed, or the host restarted). An unreadable record, or
one whose outcome is none of ``BUILD_OUTCOMES``, is UNKNOWN, naming it (hstack#5187). A ``labelled`` record while
the stamp still names an older image FAILs naming both files, with the ``record-image`` command that reconciles the
stamp: the tick starts no second build of that tag. A pool image that carries the newest tag grades from the stamp
alone: the record is not read, so a bad one cannot hide the PASS.

A stamp path that is a symlink is a FAIL naming the link and its target, and any other non-regular file (a FIFO) a
FAIL naming its mode (hstack#5091): the stage command refuses both, so grading the target would PASS while every tick
is refused, and opening a FIFO would block the board. A stamp whose metadata cannot be read is UNKNOWN, never absent.

The row's commands and recovery steps are built in ``pool_mirror_actions.py`` (hstack#5132).
"""

from __future__ import annotations

import json
import os
import shlex
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.pool_mirror_actions import (
    BUILD,
    IMAGE_TAG_STEP,
    MISSING_IMAGE,
    STAGE,
    TICK,
    WHERE,
    fail_action,
    image_problem,
    other_problems,
    tag_problems,
)
from check_platform.rows import MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_mirror_tag"
#: Equal to ``hstack_pool_mirror_stage.STAMP_VERSION`` (a test pins it).
STAMP_VERSION = 1
#: The stage step runs in every scaler tick (one a minute), and rewrites the stamp each time.
STALE_SECONDS = 1800
TARGET = "the pool image carries the newest hstack release tag of the scaler host's trusted checkout"
#: Equal to ``hstack_pool_mirror_image_record.RECORD_VERSION`` (a test pins it).
RECORD_VERSION = 1
#: A ``running`` build record older than this is a dead build: ``hstack_pool_mirror_build.BUILD_TIMEOUT_SECONDS``
#: plus its ``INTERRUPT_GRACE_SECONDS`` (a test pins the sum).
BUILD_BOUND_SECONDS = 3000
#: The build log the scaler tick's launch appends to, beside the record.
BUILD_LOG_NAME = "hstack-pool-mirror-build.log"
#: The outcomes the builder and the tick's run write; any other value is a record the row cannot grade.
BUILD_OUTCOMES = ("running", "failed", "labelled")


@dataclass(frozen=True)
class Build:
    """The image builder's record, as far as the row reads it."""

    tag: str
    outcome: str
    started: datetime
    failed_step: str | None
    error: str | None
    snapshot: str | None = None


@dataclass(frozen=True)
class Stamp:
    """The stage stamp, as far as the row reads it."""

    updated: datetime
    newest: str
    staged: str | None
    staged_dir: str | None
    image: str | None
    snapshot: str | None
    #: The image record as found when it is malformed (``repr``), else ``None``.
    bad_image: str | None = None
    #: The stamp's ``failed_attempt``: (tag, UTC time, error), or ``None``.
    failed: tuple[str, str, str] | None = None


def _entry(node: dict[str, object], key: str, field: str) -> str | None:
    entry = node[key]
    if entry is None:
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get(field), str):
        raise ValueError(f"{key} must be null or an object with a string {field!r}, got {str(entry)[:200]}")
    return str(entry[field])


def _image(node: dict[str, object]) -> tuple[str | None, str | None, str | None]:
    """The image's tag and snapshot, or the malformed record's ``repr`` as the third item. A stamp with no
    ``image`` key says nothing about the pool image: its tag is unknown, which is a FAIL, never NA (hstack#5079)."""
    if "image" not in node:
        return None, None, MISSING_IMAGE
    image = node["image"]
    if image is None:
        return None, None, None
    if not isinstance(image, dict) or not all(isinstance(image.get(key), str) and image[key]
                                              for key in ("tag", "snapshot")):
        return None, None, repr(image)[:200]  # a missing snapshot is malformed, never "snapshot None" (hstack#5109)
    return str(image["tag"]), str(image["snapshot"]), None


def _failed(node: dict[str, object]) -> tuple[str, str, str] | None:
    attempt = node.get("failed_attempt")  # absent in a stamp written before hstack#5077
    if attempt is None:
        return None
    if not isinstance(attempt, dict) or not all(isinstance(attempt.get(key), str) for key in ("tag", "at", "error")):
        raise ValueError(f"failed_attempt must be null or an object with string tag, at and error, got "
                         f"{str(attempt)[:200]}")
    return str(attempt["tag"]), str(attempt["at"]), str(attempt["error"])


def _read_regular(path: Path) -> str:
    """The text of ``path``, opened without following a link or blocking on a FIFO (hstack#5091); a descriptor that
    is not a regular file (the path was swapped after :func:`_row` checked it) raises naming the path and mode."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        mode = os.fstat(handle.fileno()).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(f"{path} is no longer a regular file when opened (mode {mode:#o})")
        return handle.read().decode("utf-8")


def _stamp(path: Path) -> Stamp:
    """The stage stamp; an unreadable or misshapen file raises naming it."""
    try:
        node = json.loads(_read_regular(path))
        if not isinstance(node, dict) or node.get("v") != STAMP_VERSION or not isinstance(node.get("newest_tag"), str):
            raise ValueError(f"expected a version-{STAMP_VERSION} stamp with a newest_tag, got {str(node)[:200]}")
        image, snapshot, bad_image = _image(node)
        return Stamp(updated=parse_instant(str(node["updated"])), newest=str(node["newest_tag"]),
                     staged=_entry(node, "staged", "tag"), staged_dir=_entry(node, "staged", "dir"),
                     image=image, snapshot=snapshot, bad_image=bad_image, failed=_failed(node))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


def _optional(node: dict[str, object], key: str) -> str | None:
    value = node.get(key)
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{key} must be null or a string, got {str(value)[:200]}")
    return value


def _snapshot_id(node: dict[str, object]) -> str | None:
    """The snapshot id as digits; ``None`` only while unlabelled. Anything else raises, so no action pastes it."""
    value = node.get("snapshot")
    if value is None and node.get("outcome") != "labelled":
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"snapshot must be a positive integer (null only before a build is labelled), got "
                         f"{str(value)[:80]!r} with outcome {str(node.get('outcome'))[:80]!r}")
    return str(value)


def _build_record(path: Path) -> Build | None:
    """The image builder's record; ``None`` before any build. An unreadable or misshapen file raises naming it."""
    try:
        node = json.loads(_read_regular(path))
        if not isinstance(node, dict) or node.get("v") != RECORD_VERSION or not all(
                isinstance(node.get(key), str) for key in ("tag", "outcome", "started")):
            raise ValueError(f"expected a version-{RECORD_VERSION} build record with a tag, an outcome and a start, "
                             f"got {str(node)[:200]}")
        if node["outcome"] not in BUILD_OUTCOMES:
            raise ValueError(f"outcome {str(node['outcome'])[:80]!r} is none of {', '.join(BUILD_OUTCOMES)}")
        return Build(str(node["tag"]), str(node["outcome"]), parse_instant(str(node["started"])),
                     _optional(node, "failed_step"), _optional(node, "error"), _snapshot_id(node))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc


def _build_row(ctx: Context, stamp: Stamp, path: Path, evidence: tuple[str, ...]) -> Row | None:
    """The build of the newest tag, while the pool image does not carry it (hstack#4711 row 5); ``None`` when the
    record is about another tag, or says nothing the stamp does not."""
    if stamp.image == stamp.newest:  # the stamp alone grades it PASS; a bad record only matters while it lags
        return None
    build = _build_record(path)
    if build is None or build.tag != stamp.newest:
        return None
    evidence, log = (*evidence, str(path)), path.parent / BUILD_LOG_NAME
    rerun = f"`{BUILD} {shlex.quote(build.tag)}` {WHERE}"
    age = (ctx.now - build.started).total_seconds()
    if build.outcome == "failed":
        return Row(ROW, SECTION, Status.FAIL, f"the pool image build of {build.tag} failed at step "
                   f"{build.failed_step or 'unnamed'}: {build.error or 'no error recorded'}", TARGET, evidence,
                   action=f"fix what the failed step names (its log is {log}), then run {rerun}; the scaler tick "
                          f"starts one build per tag and does not retry it")
    if build.outcome == "labelled":
        return _labelled_row(stamp, build, path, evidence)
    since = f"started {ctx.when(build.started)} ({age / 60.0:.0f} min ago)"
    if age <= BUILD_BOUND_SECONDS:
        ends = ctx.when(build.started + timedelta(seconds=BUILD_BOUND_SECONDS))
        return Row(ROW, SECTION, Status.WARN, f"the pool image build of {build.tag} is running: {since}", TARGET,
                   evidence, action=f"wait for it to end, by {ends} at the latest; its log is {log}")
    return Row(ROW, SECTION, Status.FAIL, f"the pool image build of {build.tag} {since} never finished, past its "
               f"{BUILD_BOUND_SECONDS // 60} min bound: it was killed or the host restarted", TARGET, evidence,
               action=f"read {log} and delete any builder box it left, then run {rerun}")


def _labelled_row(stamp: Stamp, build: Build, path: Path, evidence: tuple[str, ...]) -> Row:
    """A labelled snapshot the stamp never recorded: the tick builds this tag no more; name both files and the fix."""
    command = f"{STAGE} record-image --tag {shlex.quote(build.tag)} --snapshot {build.snapshot}"
    return Row(ROW, SECTION, Status.FAIL, f"the build record {path} says {build.tag} was built and labelled as "
               f"snapshot {build.snapshot}, but the stamp {evidence[0]} still records the pool image as "
               f"{stamp.image or 'no mirror'}", TARGET, evidence,
               action=f"check that the pool boots from snapshot {build.snapshot}, "
                      f"then run `{command}` {WHERE}; the scaler tick starts no second build of {build.tag}")


def _tag_row(stamp: Stamp, path: Path, evidence: tuple[str, ...]) -> Row | None:
    """FAIL on a recorded tag that is not a plain release-tag word (hstack#5127): the actions print the tags inside
    and around backtick-delimited commands, so a backtick in one would hand the operator a command bash cannot
    parse. The one row names every problem of the stamp in order, and its action lists each distinct recovery, the
    image replacement after every other because it stages (hstack#5132), then one tick; ``None`` when every tag is
    plain."""
    tags = tag_problems(stamp, path)
    if not tags:
        return None
    problems = [*tags, *other_problems(stamp, path)]
    steps = sorted(dict.fromkeys(step for _, step in problems), key=lambda step: step == IMAGE_TAG_STEP)
    return Row(ROW, SECTION, Status.FAIL, "; ".join(value for value, _ in problems), TARGET, evidence,
               action="; then ".join([*steps, TICK]))


def _broken_row(stamp: Stamp, path: Path, evidence: tuple[str, ...]) -> Row | None:
    """FAIL on a tag that is not a plain word (hstack#5127), naming every other problem of the stamp too; else
    :func:`_stamp_problem_row`."""
    tag_row = _tag_row(stamp, path, evidence)
    return tag_row if tag_row is not None else _stamp_problem_row(stamp, path, evidence)


def _stamp_problem_row(stamp: Stamp, path: Path, evidence: tuple[str, ...]) -> Row | None:
    """FAIL on a failed attempt at the newest tag, named first whatever the image state (hstack#5079), or on a
    missing or malformed image record (hstack#5077); ``None`` otherwise."""
    failed = stamp.failed is not None and stamp.failed[0] == stamp.newest
    problem = image_problem(stamp, path, "in the same directory" if failed else WHERE)
    if stamp.failed is not None and failed:
        tag, at, error = stamp.failed
        value = f"staging {tag} failed at {at}: {error}"  # the stage bounds the error; the cause is at its end
        carried = (f"the pool image carries {stamp.image or 'no hstack mirror'}" if problem is None
                   else "the tag the pool image carries is unknown")
        action = (f"fix what the refusal names, then {TICK}; {carried} and the last good stage is "
                  f"{stamp.staged or 'none'}")
        if problem is not None:
            value, action = f"{value}; {problem[0]}", f"{action}; {problem[1]}"
        return Row(ROW, SECTION, Status.FAIL, value, TARGET, evidence, action=action)
    if problem is not None:
        return Row(ROW, SECTION, Status.FAIL, problem[0], TARGET, evidence, action=problem[1])
    return None


def _shape_row(path: Path, mode: int, evidence: tuple[str, ...]) -> Row | None:
    """FAIL for a stamp path the stage command refuses (hstack#5091): a symlink, whose target is never graded, or
    any other non-regular file, such as a FIFO the board must not block on; ``None`` for a regular file."""
    if stat.S_ISLNK(mode):
        return Row(ROW, SECTION, Status.FAIL, f"the stage stamp {path} is a symlink to {str(path.readlink())!r}, "
                   f"which the stage step refuses", TARGET, evidence,
                   action=f"replace {path} with the stamp file itself, or remove the link, then {TICK}")
    if not stat.S_ISREG(mode):
        return Row(ROW, SECTION, Status.FAIL, f"the stage stamp {path} is not a regular file (mode {mode:#o}), "
                   f"which the stage step refuses", TARGET, evidence,
                   action=f"replace {path} with the stamp file itself, or remove it, then {TICK}")
    return None


def _row(ctx: Context, path: Path, record: Path | None) -> Row:
    evidence = (str(path),)
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return Row(ROW, SECTION, Status.UNMEASURED, f"no stage stamp at {path}", TARGET, evidence,
                   action=f"the stage step has not run on this host since the knob was turned on: read the scaler "
                          f"log for `hstack-pool-mirror-stage` lines, or {TICK}")
    except OSError as exc:  # a denied lstat is no reading, never "no stamp yet"
        raise MeasureError(f"ls -ld -- {shlex.quote(str(path))}",
                           f"cannot inspect {path}: {type(exc).__name__}: {exc}") from exc
    shape = _shape_row(path, mode, evidence)
    if shape is not None:
        return shape
    stamp = _stamp(path)
    broken = _broken_row(stamp, path, evidence)
    if broken is not None:
        return broken
    return _graded(ctx, stamp, evidence, record)


def _graded(ctx: Context, stamp: Stamp, evidence: tuple[str, ...], record: Path | None) -> Row:
    """A well-formed stamp: the build of the newest tag first when ``build_image`` is on, then its age, then its
    tags."""
    build = None if record is None else _build_row(ctx, stamp, record, evidence)
    if build is not None:
        return build
    age = (ctx.now - stamp.updated).total_seconds()
    if age > STALE_SECONDS:
        return Row(ROW, SECTION, Status.UNMEASURED, f"stamp last written {ctx.when(stamp.updated)} "
                                                    f"({age / 60.0:.0f} min ago); newest tag then {stamp.newest}",
                   TARGET, evidence, action=f"the stage step stopped running: the scaler tick runs it, so read the "
                                            f"scaler's launchd log for FATAL, or {TICK}")
    carried = "no hstack mirror" if stamp.image is None else f"{stamp.image} (snapshot {stamp.snapshot})"
    value = f"pool image carries {carried}; newest release tag {stamp.newest}; staged {stamp.staged or 'nothing'}"
    if stamp.image == stamp.newest:
        return Row(ROW, SECTION, Status.PASS, value, TARGET, evidence)
    log = (record or Path(evidence[0])).parent / BUILD_LOG_NAME
    return Row(ROW, SECTION, Status.FAIL, value, TARGET, evidence, action=fail_action(stamp, record is not None, log))


def collect(ctx: Context) -> list[Row]:
    stamp = ctx.board.pool_mirror_stamp
    if stamp is None:
        return [Row(ROW, SECTION, Status.NA, "linux_runners.pool_mirror.enabled is off: no pool image is meant to "
                                             "carry an hstack mirror", "no target")]
    path = expand(stamp, ctx.home)
    record = ctx.board.pool_mirror_image_record
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx, path, None if record is None else expand(record, ctx.home)))
