"""Section ``deploy``: a deploy that died left its lock on the target, or its run folder on this machine.

The deploy lock has no time limit, so one whose deploy died refuses every deploy from another machine until somebody
clears it, and nobody learns of it before the next deploy. ``deploy_locks_stranded`` says so earlier. Who holds a lock,
and whether that process is gone, is the lock's own test: ``scripts/deploy_lock_state.sh`` (the ``deploy`` template
group) runs it and only reads. Age alone never makes a lock stranded.

* WARN when the holder of the lock, or the owner of a run folder, is a process of this machine that is gone;
* UNKNOWN when the lock's holder cannot be judged from here (another machine took it, or the record is missing), or the
  target cannot be read;
* PASS when nothing is held, or a running deploy holds it. A run folder without a readable owner is named, not graded;
* UNMEASURED without ``--live`` when nothing is stranded here: only the target knows its lock, and a default run
  does not ask it;
* NA when the repository has no deploy group, or names no ``deploy.target``.

Ported from the reference's ``hygiene_deploy_locks`` (qtp-reference-2026-12). No lock is released here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from check_platform.bounded_command import run_bounded
from check_platform.context import Context, guarded
from check_platform.rows import BOARD_COMMAND, VALUE_CHARS, MeasureError, Row, Status

SECTION: Final = "deploy"
PLACE: Final = 40
ROW: Final = "deploy_locks_stranded"
SCRIPT: Final = "deploy_lock_state.sh"
TARGET: Final = "no deploy lock or run folder whose deploy is gone"
READ_SECONDS: Final = 90.0
STATES: Final = ("dead", "alive", "unproven")


@dataclass(frozen=True)
class Held:
    """One lock or run folder: ``state`` is one of :data:`STATES`."""

    state: str
    seconds: int
    place: str
    holder: str

    def __str__(self) -> str:
        return f"{self.place}: {self.state}, {self.seconds / 3600:.1f} h old, holder {self.holder or '<no record>'}"


def _target(ctx: Context) -> str | None:
    """The rendered ``deploy.target``; ``None`` without the deploy group, or when it is not set."""
    config = ctx.scripts_dir / "deploy_config.sh"
    if not config.exists() or not (ctx.scripts_dir / SCRIPT).exists():
        return None
    found = re.search(r"^DEPLOY_TARGET='([^']*)'$", config.read_text(encoding="utf-8"), re.MULTILINE)
    if found is None:
        raise MeasureError(f"read {config}", "it has no DEPLOY_TARGET line")
    return found.group(1) or None


def read(ctx: Context, where: str) -> list[Held]:
    """The locks on the ``target``, or the run folders on this machine (``local``)."""
    argv = ["bash", str(ctx.scripts_dir / SCRIPT), where]
    proc = run_bounded(argv, cwd=ctx.repo_root, seconds=READ_SECONDS,
                       waiting_for="the deploy target" if where == "target" else "this machine's run folders")
    if proc.returncode != 0:
        raise MeasureError(" ".join(argv), f"exit {proc.returncode}: {proc.stderr.strip()[-300:]}")
    found = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or parts[0] not in STATES or not re.fullmatch(r"-?\d+", parts[1]):
            raise MeasureError(" ".join(argv), f"a line this cannot read: {line[:200]!r}")
        found.append(Held(parts[0], int(parts[1]), parts[2], parts[3]))
    return found


def _locks(ctx: Context, stranded_here: bool) -> tuple[list[Held], str]:
    """The locks on the target, and why they are not known: a failed look hides no folder found stranded here."""
    try:
        return read(ctx, "target"), ""
    except MeasureError as exc:
        if not stranded_here:
            raise
        return [], str(exc)


def _advice(locks: list[Held], known: bool) -> str:
    """What clears the stranded ones; the lock on the target is named for removal only when its own holder is gone."""
    if any(one.state == "dead" for one in locks):
        return ("a deploy from this machine clears lock and run folders when it starts. To deploy from another one, make "
                "sure that no deploy runs, then remove the lock by hand as its refusal prints it")
    advice = "a deploy from this machine clears these run folders when it starts"
    return advice if known else f"{advice}; `{BOARD_COMMAND} --section deploy --live` reads the lock on the target"


def _row(ctx: Context) -> Row:
    if _target(ctx) is None:
        return Row(ROW, SECTION, Status.NA, "no deploy target: the deploy group is not in use here, or deploy.target "
                                            "is not set", TARGET)
    asked = ctx.live and not ctx.offline
    folders = read(ctx, "local")
    locks, unread = _locks(ctx, any(one.state == "dead" for one in folders)) if asked else ([], "")
    evidence = tuple(str(one)[:VALUE_CHARS] for one in (*locks, *folders)) + ((unread,) if unread else ())
    if dead := [one for one in (*locks, *folders) if one.state == "dead"]:
        blind = " here, and the target's lock could not be read" if unread else ""
        value = f"{len(dead)} stranded{blind}: {'; '.join(map(str, dead))}"
        return Row(ROW, SECTION, Status.WARN, value[:VALUE_CHARS], TARGET,
                   evidence, _advice(locks, asked and not unread))
    if unproven := [one for one in locks if one.state == "unproven"]:
        return Row(ROW, SECTION, Status.UNKNOWN, f"held, and not from here: {unproven[0]}"[:VALUE_CHARS], TARGET,
                   evidence, "look on the machine the holder names whether that deploy still runs; only if it does "
                             "not, remove the lock by hand as its refusal prints it")
    running = sum(one.state == "alive" for one in (*locks, *folders))
    unowned = sum(one.state == "unproven" for one in folders)
    value = f"none stranded, {running} in use, {unowned} run folder(s) without a judgeable owner"
    if not asked:
        return Row(ROW, SECTION, Status.UNMEASURED, f"on this machine {value}; the target's lock was not read", TARGET,
                   evidence, f"`{BOARD_COMMAND} --section deploy --live` reads the lock on the deploy target")
    return Row(ROW, SECTION, Status.PASS, value, TARGET, evidence)


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx))
