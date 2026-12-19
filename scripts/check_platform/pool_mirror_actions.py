"""The ACTION text of check-platform's ``ci_pool_mirror_tag`` row (``pool_mirror.py``): its commands and recovery steps.

Every command an action prints is one bash accepts pasted (hstack#5095): no ``cd`` and no ``<...>`` placeholder, the
directory said in prose (:data:`WHERE`) and every value placeholder a bare word (``TAG``, ``SNAPSHOT_ID``). No action
pastes a recorded tag that is not a plain release-tag word (hstack#5127).

A snapshot the stamp records with a rejected tag has no plain release tag to record, so its recovery replaces it: a
plain tag is staged, a replacement snapshot built and rolled out from that stage, and only then recorded, never the
existing snapshot under another tag (hstack#5132). A missing or malformed image record keeps its conditional repair,
the ``null`` of a pool that carries no mirror, beside the ``record-image`` command (hstack#5132).
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from check_platform.pool_mirror import Stamp

#: :func:`pool_mirror._image`'s marker for a stamp with no ``image`` key.
MISSING_IMAGE = "<no image key>"
#: The stage command as bash accepts it pasted (hstack#5095): no ``cd`` and no ``<...>`` placeholder.
STAGE = "python3 hstack_pool_mirror_stage.py"
#: Where to run :data:`STAGE` and :data:`BUILD`, said in prose outside the command.
WHERE = "in the linux-runners scripts directory on the scaler host"
TICK = f"run `{STAGE} tick` {WHERE}"
#: The builder as bash accepts it pasted, the tag appended; run :data:`WHERE`.
BUILD = "python3 hstack_pool_mirror_image.py build --tag"
#: Equal to ``hstack_pool_mirror_image_record.RECORD_NAME``: the record the scaler tick's build writes.
RECORD_NAME = "hstack-pool-mirror-image.json"
_RECORD = f"{STAGE} record-image --tag TAG --snapshot SNAPSHOT_ID"
_DOCS = "docs/hcloud-ci-scaler.md, \"A verified hstack mirror\""
#: A tag the actions can print inside a backtick-delimited command and in prose (hstack#5127).
_PLAIN_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_CHECKOUT_STEP = "rename or delete the rejected tag in the trusted checkout the stage step reads"
#: The booted snapshot carries the rejected tag, so it is replaced before anything is recorded (hstack#5132). It
#: stages, so the row puts it after every step that unblocks staging. While ``build_image`` is on, the scaler
#: tick's build is waited for, and the direct builder is offered only once that attempt's record names the staged
#: tag and reads ``failed``: the builder takes no launcher lock, so running it beside a live launch would start a
#: second build of the tag, and a failed record left by an earlier tag precedes the launch of the staged one. A
#: record that already reads ``labelled`` while the stamp still names the rejected tag is recorded, never waited for:
#: the tick starts no second build of a tag, and this row returns before the labelled-build row could say so.
IMAGE_TAG_STEP = (
    f"the pool boots from a snapshot recorded with that tag, which has no plain release tag to record, so replace "
    f"it: stage a plain release tag with `{STAGE} tick` {WHERE}; build and roll out a replacement snapshot from that "
    f"stage: while linux_runners.pool_mirror.build_image is on, the scaler tick launches that build once per tag, so "
    f"wait for it to label and record the replacement, and only if its record {RECORD_NAME} (beside the stamp) "
    f"names the staged tag and reads failed, never running, fix what it names and rerun it with `{BUILD} TAG` in the "
    f"same directory; a failed record for any other tag is an earlier build, so wait for the scaler tick, which "
    f"launches the staged tag's build, and run no builder beside it; if that record already reads labelled for the "
    f"staged tag while the stamp still names the rejected tag, the tick starts "
    f"no second build of it: check that the pool boots from the record's snapshot and record it as below, without "
    f"building again; while build_image is off, build it by hand ({_DOCS}, steps 2 and 3; moving the snapshot label "
    f"is the operator's step); after a hand build, or for that labelled record, record the replacement with "
    f"`{_RECORD}` in the same directory, TAG being the plain tag staged and SNAPSHOT_ID the replacement snapshot (the "
    f"labelled record's snapshot)"
)
#: A missing or malformed image record: the fixed command, or the null of a pool with no mirror (hstack#5132).
_IMAGE_RECORD_STEP = (f"record the snapshot the pool boots from with `{_RECORD}` {WHERE}, using its plain release "
                      f"tag, or set the stamp's image field to null if no pool image carries a mirror")


def fail_action(stamp: Stamp, build_on: bool, log: Path) -> str:
    """The next step while the pool image lags the newest tag: stage it, let the tick build it, or build it by hand.
    With ``build_on`` the row reaches this only while no build record names the newest tag (``pool_mirror._build_row``
    grades one that does), so the tick's launch is still to come and no direct build is offered (hstack#5287)."""
    if stamp.staged != stamp.newest:
        return (f"the stage step has not staged {stamp.newest} (staged: {stamp.staged or 'nothing'}): read the scaler "
                f"log for its `hstack-pool-mirror-stage: REFUSED` line, fix what it names, and {TICK}")
    if build_on:  # the IMAGE_TAG_STEP rule (hstack#5235): no direct builder beside the tick's pending launch
        return (f"the scaler tick starts the pool image build of {stamp.newest} on its next tick, once per tag (its "
                f"log is {log}): wait for it, and run no builder beside it, because the builder takes no launcher "
                f"lock and would start a second build of {stamp.newest}; once its record {RECORD_NAME} (beside that "
                f"log) names {stamp.newest} and reads failed, this row names the failed step and the command to "
                f"rerun; a failed record for any other tag is an earlier build; if no build of {stamp.newest} "
                f"starts, read the scaler log for `hstack-pool-mirror-build` lines and fix what they name")
    return (f"build a pool snapshot from the stage {stamp.staged_dir} ({_DOCS}, steps 2 and 3; moving the snapshot "
            f"label is the operator's step), then run "
            f"`{STAGE} record-image --tag {shlex.quote(stamp.newest)} --snapshot SNAPSHOT_ID` {WHERE}, "
            f"SNAPSHOT_ID being the new snapshot; until then a sync PR to {stamp.newest} fails its drift guard on the "
            f"pool")


def image_problem(stamp: Stamp, path: Path, where: str = WHERE) -> tuple[str, str] | None:
    """The value and action for a missing or malformed image record; ``None`` for a well-formed one. ``where``
    says where to run the command, whose TAG and SNAPSHOT_ID are those of the snapshot the pool boots from."""
    if stamp.bad_image == MISSING_IMAGE:
        return (f"the stamp {path} has no image record, so the tag the pool image carries is unknown; newest "
                f"release tag {stamp.newest}",
                f"record the snapshot the pool boots from with `{_RECORD}` {where}, "
                f"or set `image` to null if no pool image carries a mirror; the stage step prunes no stage until then")
    if stamp.bad_image is not None:
        return (f"the image record in {path} is malformed: {stamp.bad_image}; newest release tag {stamp.newest}",
                f"set `image` in {path} to null, or to the record `{_RECORD}` writes ({where}) "
                f"for the snapshot the pool boots from; the stage step refuses to run until then")
    return None


def tag_problems(stamp: Stamp, path: Path) -> list[tuple[str, str]]:
    """(value, recovery step) for each recorded tag that is not a plain release-tag word, in field order. The tag is
    named as found, never stripped, and no step pastes it into a command."""
    problems: list[tuple[str, str]] = []
    for field, tag in (("newest_tag", stamp.newest), ("staged", stamp.staged), ("image", stamp.image)):
        if tag is not None and _PLAIN_TAG.fullmatch(tag) is None:
            problems.append((f"the stamp {path} records {field} {tag!r}, which is not a plain release-tag word "
                             f"(letters, digits, and . _ + - after the first character)",
                             IMAGE_TAG_STEP if field == "image" else _CHECKOUT_STEP))
    return problems


def other_problems(stamp: Stamp, path: Path) -> list[tuple[str, str]]:
    """(value, recovery step) for a failed attempt at the newest tag, then for a missing or malformed image record,
    whose step keeps the null repair of a pool with no mirror (hstack#5132)."""
    problems: list[tuple[str, str]] = []
    if stamp.failed is not None and stamp.failed[0] == stamp.newest:
        tag, at, error = stamp.failed
        problems.append((f"staging {tag} failed at {at}: {error}", "fix what the refusal names"))
    image = image_problem(stamp, path)
    if image is not None:
        problems.append((image[0], _IMAGE_RECORD_STEP))
    return problems
