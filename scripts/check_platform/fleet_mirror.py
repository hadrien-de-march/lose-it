"""Section ``ci``: do the pool machines that already ran when a release came have its tag?

A pool machine keeps the hstack mirror of the image it was built from. One that was built before a release and still
takes jobs fails the ``managed-drift-guard`` of every sync pull request to it, until the scaler has sent it the tag
(``hstack_pool_mirror_fleet.py``, in the linux-runners ``scripts`` directory). That command records each machine in
``hstack-fleet-mirror.json`` beside the stage stamp. This row grades the record against the pool image in use:

* NA: ``linux_runners.pool_mirror.enabled`` is off, no pool image carries a mirror (``ci_pool_mirror_tag`` grades
  that), or a finished send left a machine alone over :data:`LEFT_ALONE_SECONDS` ago: nothing reads whether it still
  runs;
* PASS: every older machine has the tag and the scaler closed the record (``settled``), or the image came into use at
  most :data:`WINDOW_SECONDS` ago;
* WARN: past that window the record is not settled, whatever its machines say (one of the older image could still turn
  up after its last listing), a machine lacks the tag, or the record is still about the image before;
* UNMEASURED: past that window there is no record at all;
* UNKNOWN: the stamp or the record cannot be read (the row names it).
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.review_mirror import WHERE, read_object
from check_platform.rows import Row, Status

SECTION = "ci"
ROW = "ci_running_machines_tag"
#: Equal to ``hstack_pool_mirror_fleet_record.RECORD_NAME`` and ``RECORD_VERSION`` (a test pins them).
RECORD_NAME = "hstack-fleet-mirror.json"
RECORD_VERSION = 1
#: The scaler looks for late machines until 15 min after a new image, starts the send with each new process of its own
#: (about every 15 min) and ends one send within 18 min (a test pins the first and the last).
WINDOW_SECONDS = 3600
#: The record stops being written once nothing is left to send, so it cannot say when a machine it left alone is gone.
LEFT_ALONE_SECONDS = 86400
TARGET = "every pool machine older than the pool image in use has the image's hstack release tag"


@dataclass(frozen=True)
class Image:
    """The pool image in use, from the stage stamp."""

    tag: str
    snapshot: int
    since: datetime


@dataclass(frozen=True)
class Sent:
    """The record of the sends: the image it is about, when it was written, and each older machine."""

    tag: str
    snapshot: int
    updated: datetime
    #: Written once every machine is served or left alone and no older one can turn up any more.
    settled: bool
    machines: Mapping[str, Mapping[str, object]]


def image_in_use(stamp: Path) -> Image | None:
    """The stamp's image; ``None`` while no pool image carries a mirror."""
    node = read_object(stamp).get("image")
    if node is None:
        return None
    if not isinstance(node, dict):
        raise ValueError(f"{stamp}: image is {str(node)[:120]}, expected an object")
    try:
        return Image(str(node["tag"]), int(str(node["snapshot"])), parse_instant(str(node["recorded_at"])))
    except (KeyError, ValueError) as exc:
        raise ValueError(f"{stamp}: its image entry cannot be read ({type(exc).__name__}: {exc})") from exc


def sent_record(record: Path) -> Sent | None:
    """The record, or ``None`` when there is none."""
    if not os.path.lexists(record):
        return None
    node = read_object(record)
    machines = node.get("machines")
    if node.get("v") != RECORD_VERSION or not isinstance(machines, dict) \
            or not all(isinstance(entry, dict) for entry in machines.values()):
        raise ValueError(f"{record}: expected a version-{RECORD_VERSION} record with per-machine objects")
    try:
        if not isinstance(settled := node["settled"], bool):
            raise ValueError(f"settled is {settled!r}, expected true or false")
        updated = parse_instant(str(node["updated"]))
        return Sent(str(node["tag"]), int(str(node["snapshot"])), updated, settled, machines)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"{record}: cannot be read ({type(exc).__name__}: {exc})") from exc


def _late_text(name: str, entry: Mapping[str, object]) -> str:
    then = "left alone" if entry.get("left_alone") else "to be tried again"
    reason = str(entry.get("reason") or "no send to it has ended yet")[:300]
    return f"machine {name} has {entry.get('tag') or 'no known tag'} ({then}: {reason})"


def _late_row(ctx: Context, image: Image, sent: Sent, late: Mapping[str, Mapping[str, object]], log: Path,
              evidence: tuple[str, ...]) -> Row:
    """Past the window: a send that is not finished, else the machines that a finished one left alone."""
    named = "; ".join(_late_text(name, entry) for name, entry in late.items())
    if not sent.settled or not all(entry.get("left_alone") for entry in late.values()):
        what = named or "a machine of the older image could still turn up"
        return Row(ROW, SECTION, Status.WARN, f"the send of {image.tag} is not finished, as last written "
                   f"{ctx.when(sent.updated)}: {what}", TARGET, evidence,
                   action=f"read {log} and fix what it names; the next scaler process tries again, or run "
                          f"`python3 hstack_pool_mirror_fleet.py run` {WHERE}")
    if (ctx.now - sent.updated).total_seconds() > LEFT_ALONE_SECONDS:
        return Row(ROW, SECTION, Status.NA, f"{', '.join(late)} got no {image.tag}, as last written "
                   f"{ctx.when(sent.updated)}; nothing reads whether they still run", TARGET, evidence)
    return Row(ROW, SECTION, Status.WARN, f"without {image.tag}: {named}", TARGET, evidence,
               action=f"rerun a `managed-drift-guard` job that failed there; the machine is gone once the scaler "
                      f"retires it. {log} has the whole reason")


def _no_send_row(ctx: Context, image: Image, sent: Sent | None, log: Path, evidence: tuple[str, ...]) -> Row:
    """Past the window, and no send for the image in use is on record."""
    came = f"the pool image with {image.tag} came into use {ctx.when(image.since)}"
    action = f"each new scaler process starts the send: read its log for `hstack-fleet-mirror` lines, and {log}"
    if sent is None:
        return Row(ROW, SECTION, Status.UNMEASURED, f"{came}, and there is no record of a send", TARGET, evidence,
                   action=action)
    return Row(ROW, SECTION, Status.WARN, f"{came}, and the last send on record is {sent.tag}", TARGET, evidence,
               action=action)


def _row(ctx: Context, stamp: Path, record: Path) -> Row:
    evidence = (str(stamp), str(record))
    image = image_in_use(stamp)
    if image is None:
        return Row(ROW, SECTION, Status.NA, "no pool image in use carries an hstack mirror", "no target", evidence)
    sent, log = sent_record(record), record.with_suffix(".log")
    current = sent is not None and (sent.tag, sent.snapshot) == (image.tag, image.snapshot)
    late = {name: entry for name, entry in sent.machines.items() if entry.get("tag") != image.tag} if sent else {}
    if sent is not None and current and sent.settled and not late:
        value = (f"{len(sent.machines)} machine(s) older than the image in use, each with {image.tag}" if sent.machines
                 else f"no machine older than the image with {image.tag} was running, as of {ctx.when(sent.updated)}")
        return Row(ROW, SECTION, Status.PASS, value, TARGET, evidence)
    if (ctx.now - image.since).total_seconds() <= WINDOW_SECONDS:
        return Row(ROW, SECTION, Status.PASS, f"the image with {image.tag} came into use {ctx.when(image.since)}; the "
                   f"send to the machines that already ran is within its {WINDOW_SECONDS // 60} min window", TARGET,
                   evidence)
    if sent is None or not current:
        return _no_send_row(ctx, image, sent, log, evidence)
    return _late_row(ctx, image, sent, late, log, evidence)


def collect(ctx: Context) -> list[Row]:
    stamp = ctx.board.pool_mirror_stamp
    if stamp is None:
        return [Row(ROW, SECTION, Status.NA, "linux_runners.pool_mirror.enabled is off: no pool machine is meant to "
                                             "carry an hstack mirror", "no target")]
    path = expand(stamp, ctx.home)
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx, path, path.parent / RECORD_NAME))
