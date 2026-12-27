"""Section ``ci``: the permanent runners the repository declares are online and carry the labels their jobs ask for.

A permanent runner that goes offline, or loses a label, leaves no trace but a longer queue: ``ci_fixed_runner_idle``
looks only at runners that are online, and ``ci_review_listeners`` only at the review labels. GitHub's listing says what
is registered, not what should be, so both rows grade ``check_platform.expected_runners`` alone (unset: the permanent
runners ``linux_runners`` declares as this repository's own). A runner outside that list is never graded, so a throwaway
box or a laptop outside its duty hours raises nothing.

* ``ci_declared_runners_online``: WARN when a declared runner is not registered here, or not online;
* ``ci_declared_runners_labels``: WARN when a registered one lacks a declared label (GitHub ignores their case). A label
  it carries beside them is not graded.

UNKNOWN when GitHub's listing cannot be read whole. NA when no runner is declared: nothing is read then. The listing is
the one ``ci_secrets_box`` and ``ci_review_listeners`` read: a pass that ran one of them asks GitHub for nothing more.
Ported from the reference's ``runners_declared_online`` and ``runners_labels`` (qtp-reference-2026-12). Read-only: a
runner is never restarted, registered or relabelled here.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from check_platform.context import Context, guarded
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status
from check_platform.secrets_box_row import Runner, carried, registered

SECTION: Final = "ci"
PLACE: Final = 70
ONLINE_ROW: Final = "ci_declared_runners_online"
LABELS_ROW: Final = "ci_declared_runners_labels"
KEY: Final = "check_platform.expected_runners"
ONLINE_TARGET: Final = "every declared permanent runner is registered and online"
LABELS_TARGET: Final = "every declared permanent runner carries its declared labels"
Declared = dict[str, tuple[str, ...]]


def declared(ctx: Context) -> Declared:
    """Each declared runner's name and labels, from the rendered config; a shape this cannot read raises."""
    raw = ctx.board.expected_runners
    if raw is None:
        return {}
    try:
        assert isinstance(raw, list)
        return {str(one["name"]): tuple(str(label) for label in one["labels"]) for one in raw}
    except (AssertionError, KeyError, TypeError) as exc:
        raise MeasureError("read scripts/check_platform/config.json",
                           f"'expected_runners' must be a list of {{name, labels}}, got {raw!r}"[:300]) from exc


def _listed(ctx: Context) -> dict[str, Runner]:
    """The registered runners by name, in lower case: GitHub compares runner names so."""
    return {str(runner.get("name")).casefold(): runner for runner in registered(ctx)}


def online_row(ctx: Context) -> Row:
    wanted, listed = declared(ctx), _listed(ctx)
    absent = [f"{name} is not registered" for name in wanted if name.casefold() not in listed]
    down = [f"{name} is {listed[name.casefold()].get('status')}" for name in wanted
            if name.casefold() in listed and listed[name.casefold()].get("status") != "online"]
    value = f"{len(wanted) - len(absent) - len(down)} of {len(wanted)} online"
    if not absent and not down:
        return Row(ONLINE_ROW, SECTION, Status.PASS, value, ONLINE_TARGET, tuple(wanted))
    action = ("on its machine, read why the runner's service is down and start it, or register the runner again; its "
              f"jobs queue until then. If it was retired, take it out of `{KEY}` or, where that is unset, out of "
              "`linux_runners.pool.guest_boxes[].dedicated_runners`")
    return Row(ONLINE_ROW, SECTION, Status.WARN, f"{value}: {'; '.join(absent + down)}"[:VALUE_CHARS], ONLINE_TARGET,
               tuple(absent + down), action)


def labels_row(ctx: Context) -> Row:
    listed, lacking = _listed(ctx), []
    wanted = {name: labels for name, labels in declared(ctx).items() if labels and name.casefold() in listed}
    for name, labels in wanted.items():
        have = carried(listed[name.casefold()])
        if missing := [label for label in labels if label.casefold() not in have]:
            lacking.append(f"{name} lacks {', '.join(missing)}")
    if not wanted:
        return Row(LABELS_ROW, SECTION, Status.NA, "no registered runner has declared labels", LABELS_TARGET)
    if not lacking:
        return Row(LABELS_ROW, SECTION, Status.PASS, f"{len(wanted)} runner(s) carry their labels", LABELS_TARGET)
    return Row(LABELS_ROW, SECTION, Status.WARN, "; ".join(lacking)[:VALUE_CHARS], LABELS_TARGET, tuple(lacking),
               "add the missing label to the runner in the repository's Actions settings: no job that asks for it can "
               f"run there. If the label was retired, take it out of `{KEY}` or, where that is unset, out of "
               "`linux_runners.provisioning.instances[].labels`")


def collect(ctx: Context) -> list[Row]:
    rows: tuple[tuple[str, str, Callable[[Context], Row]], ...] = (
        (ONLINE_ROW, ONLINE_TARGET, online_row), (LABELS_ROW, LABELS_TARGET, labels_row))
    if not ctx.board.expected_runners:
        return [Row(name, SECTION, Status.NA, f"no permanent runner to grade: {KEY} is `[]`, or is unset and "
                                              "linux_runners declares none of its own", target) for name, target, _build in rows]
    return [row for name, target, build in rows
            for row in guarded(name, SECTION, target, lambda build=build: build(ctx))]  # type: ignore[misc]
