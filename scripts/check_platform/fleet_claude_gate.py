"""Section ``fleet_claude_gate`` (programme claude-review-budget-2026-12, row 8; hstack#6573): is each repository
READY for gated Claude reviews, graded apart from whether its rotation lists a Claude rung today.

Founders' decisions, 2026-12-16 (hstack#6573): every Claude reviewer rung runs last and only with the founders'
approval, 20 reviews per approval; ONE fleet ledger, in hstack (D2; per-repository ledgers are not supported). A
Claude rung is one account shared by every repository, and the gate lives in each repository's review script, so a
repository that has not synced, runs its own review script, or counts in another ledger can spend that account with
no approval. "No Claude in rotation" proves "safe now", never "ready": the release row restores a Claude rung only
where ``ready`` is true.

Active only in LIST mode (``check_platform.consumers`` is set): one row ``fleet_claude_gate/<name>`` per listed
consumer AND one for the board's own repository; outside it, one NA row. Readiness, judged as if Claude rungs were
added at the end:

* (a) ledger: its ``review.claude_grants.ledger_repo`` (absent: itself) is the fleet ledger, this board's own
  ``ledger_repo`` (absent: this repository);
* (b) gate: its pin is at or above ``review.claude_grants.gate_release`` of this board's ``.hstack.yaml`` (the first
  release carrying the gate; unset: nobody is ready by version) AND its review script is not in ``sync_exclude``;
  OR its default-branch head carries a passing ``claude-review-gate-adoption`` status whose script blob is the
  blob of the review script at that head (a changed script makes it stale) and whose ledger is the fleet ledger.
  The board's own repository is judged on that status only: it is never exempt. While the head carries none yet (the
  check runs for a minute or two after each push, and a newer push replaces a waiting one), the newest status of the
  :data:`~.fleet_claude_gate_reads.LOOKBACK` commits before it is judged by the same rule: it holds only for the same
  script blob, and a failed one still fails. That holds for the board's own repository and for a consumer whose review
  script is its own. A consumer with hstack's script is judged on its head alone, which spares ten calls for each.

Grades: Claude in rotation and ready PASS; Claude in rotation and not ready FAIL; no Claude and ready PASS ("Claude
may be restored"); no Claude and not ready WARN ("safe now, NOT ready"); any failed read UNKNOWN, never safe nor
ready. The row's JSON carries ``rotation_has_claude`` and ``ready`` as two fields.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial

from check_platform import fleet_claude_gate_reads as reads
from check_platform.claude_reviews_ledger import ledger_repo
from check_platform.config import Consumer
from check_platform.consumer_census import HSTACK_YAML
from check_platform.context import Context
from check_platform.owner_reader import owner_runner
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status, unknown_row

SECTION = "fleet_claude_gate"
PLACE = 10
ROW = "fleet_claude_gate"
TARGET = ("a Claude rung in a rotation only where the gate is proven ready: the fleet ledger, and the gate release "
          "synced or a current claude-review-gate-adoption status")
_CLAUDE_RUNG = re.compile(r"claude[\w-]*")
_PASS = re.compile(r"pass script=(?P<blob>[0-9a-f]{40}) ledger=(?P<ledger>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)")
ADOPT_ACTION = ("run templates/scripts/claude_review_gate_adoption_check.sh on its review script in its CI on every "
                "push to its default branch, with --publish-* set, so the status binds the script it executes")


@dataclass(frozen=True)
class FleetGateRow(Row):
    """A row with the two answers the release row reads apart: is Claude in rotation, is the repository ready."""

    #: ``None`` when the rotation could not be read.
    rotation_has_claude: bool | None = None
    ready: bool = False

    def to_json(self) -> dict[str, object]:
        return {**super().to_json(), "rotation_has_claude": self.rotation_has_claude, "ready": self.ready}


@dataclass(frozen=True)
class Fleet:
    """What every row is graded against: the fleet ledger and the first release carrying the gate."""

    ledger: str
    gate_release: tuple[int, ...] | None


@dataclass(frozen=True)
class Readiness:
    ready: bool
    basis: str = ""
    #: (what is missing, the action that supplies it); empty when ready.
    faults: tuple[tuple[str, str], ...] = field(default_factory=tuple)


def fleet(ctx: Context) -> Fleet:
    text = (ctx.repo_root / HSTACK_YAML).read_text(encoding="utf-8") if (ctx.repo_root / HSTACK_YAML).is_file() else ""
    release = reads.grants_block(text, str(ctx.repo_root / HSTACK_YAML)).get("gate_release")
    if release is not None and not (isinstance(release, str) and re.fullmatch(r"\d+\.\d+\.\d+", release)):
        raise MeasureError(f"read {ctx.repo_root / HSTACK_YAML}",
                           f"review.claude_grants.gate_release is {release!r}, not <major>.<minor>.<patch>")
    return Fleet(ledger_repo(ctx), tuple(int(n) for n in release.split(".")) if release else None)


def _shown(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def ledger_fault(repo: str, config: reads.RepoConfig, fleet_: Fleet) -> tuple[str, str] | None:
    resolved = config.ledger_repo or repo
    if resolved.lower() == fleet_.ledger.lower():
        return None
    named = resolved if config.ledger_repo else f"{repo} (no ledger_repo: its own)"
    return (f"its ledger is {named}, not the fleet ledger {fleet_.ledger}",
            f"set review.claude_grants.ledger_repo: {fleet_.ledger} in its .hstack.yaml")


def excluded_by(entries: tuple[str, ...], path: str) -> str | None:
    """The ``sync_exclude`` entry that keeps ``path`` out of sync (an exact path or ``<dir>/**``, a ``!`` negation
    winning), the rule of ``hstack.sync_exclude_entry``; ``None`` when ``path`` is synced."""
    if f"!{path}" in entries:
        return None
    return next((entry for entry in entries if entry == path
                 or (entry.endswith("/**") and path.startswith(entry[:-2]))), None)


def own_script(config: reads.RepoConfig) -> str | None:
    """The ``sync_exclude`` entry that makes the review script the repository's own; ``None`` when hstack renders it."""
    paths = ("templates/ci/agent-review.sh", *(f"{folder}/{reads.REVIEW_SCRIPT}" for folder in reads.REVIEW_DIRS))
    return next((entry for path in paths if (entry := excluded_by(config.sync_exclude, path))), None)


def version_fault(config: reads.RepoConfig, fleet_: Fleet) -> tuple[str, str] | None:
    if fleet_.gate_release is None:
        return ("gate release not recorded (review.claude_grants.gate_release of the board's .hstack.yaml)",
                "the release row records the first release carrying the gate in the board's .hstack.yaml")
    if config.pin is None or config.pin < fleet_.gate_release:
        pin = _shown(config.pin) if config.pin else "nothing"
        return (f"it pins {pin}, below the gate release {_shown(fleet_.gate_release)}",
                f"sync it to hstack {_shown(fleet_.gate_release)} or later and merge the sync PR")
    entry = own_script(config)
    return (f"its review script is its own (sync_exclude {entry})", ADOPT_ACTION) if entry else None


def adoption_fault(evidence: reads.Adoption, fleet_: Fleet) -> tuple[str, str] | None:
    head = evidence.head[:9]
    if not evidence.script:
        return f"no {reads.REVIEW_SCRIPT} in {' or '.join(reads.REVIEW_DIRS)} at its head {head}", ADOPT_ACTION
    if evidence.status is None:
        return f"no {reads.ADOPTION_CONTEXT} status on its default-branch head {head}{evidence.looked}", ADOPT_ACTION
    found = _PASS.fullmatch(evidence.status["description"])
    if evidence.status["state"] != "success" or found is None:
        return (f"its {reads.ADOPTION_CONTEXT} status at {evidence.status_at[:9]} is {evidence.status['state']}: "
                f"{evidence.status['description'][:120]}", f"fix what the status names, then {ADOPT_ACTION}")
    if found["blob"] != evidence.blob:
        return (f"its adoption status is stale: it names script blob {found['blob'][:9]}, {evidence.script} at {head} "
                f"is {evidence.blob[:9]}", ADOPT_ACTION)
    if found["ledger"].lower() != fleet_.ledger.lower():
        return (f"its adoption status names ledger {found['ledger']}, not the fleet ledger {fleet_.ledger}",
                f"set review.claude_grants.ledger_repo: {fleet_.ledger}, then {ADOPT_ACTION}")
    return None


def readiness(ledger: tuple[str, str] | None, version: tuple[str, str] | None,
              read_adoption: Callable[[], reads.Adoption], fleet_: Fleet) -> Readiness:
    """Ready when the ledger is the fleet's AND (the version path holds OR the adoption status holds). The
    adoption evidence is read only when the version path fails."""
    faults, basis = [ledger] if ledger else [], "its pin carries the gate and its review script is synced"
    if version is not None:
        evidence = read_adoption()
        found = adoption_fault(evidence, fleet_)
        head = evidence.head[:9]
        source = (f"a current adoption status at {head}" if evidence.status_at == evidence.head else
                  f"no adoption status at head {head} yet, the earlier one at {evidence.status_at[:9]}")
        basis = f"{source} binds {evidence.script} {evidence.blob[:9]}"
        faults += [version, found] if found else []
    return Readiness(not faults, "" if faults else basis, tuple(faults))


def _row(name: str, status: Status, value: str, action: str, claude: bool, ready: bool) -> FleetGateRow:
    return FleetGateRow(f"{ROW}/{name}", SECTION, status, value[:VALUE_CHARS], TARGET, (), action,
                        rotation_has_claude=claude, ready=ready)


def grade(name: str, rotation: reads.Rotation, ready: Readiness) -> FleetGateRow:
    """The four grades of a read repository; see the module docstring."""
    claude = [rung for rung in rotation.names if _CLAUDE_RUNG.fullmatch(rung)]
    shown = " ".join(rotation.names) or "<empty>"
    missing = "; ".join(text for text, _ in ready.faults)
    fixes = "; ".join(dict.fromkeys(action for _, action in ready.faults))
    if claude and ready.ready:
        value = f"Claude in rotation ({shown}, from {rotation.source}) and ready: {ready.basis}"
        return _row(name, Status.PASS, value, "", True, True)
    if claude:
        value = f"Claude rung(s) {' '.join(claude)} in rotation ({rotation.source}) without proven readiness: {missing}"
        action = (f"remove {' '.join(claude)} from its {reads.ROTATION_VARIABLE} now (gh variable set "
                  f"{reads.ROTATION_VARIABLE} --repo <its repo> --body '<the non-Claude rungs>'); then {fixes}")
        return _row(name, Status.FAIL, value, action, True, False)
    if ready.ready:
        return _row(name, Status.PASS, f"ready; Claude may be restored ({ready.basis}); rotation {shown}", "",
                    False, True)
    return _row(name, Status.WARN, f"safe now (rotation {shown}), NOT ready: {missing}", fixes, False, False)


OWN_SCRIPT = ("its review script is the board repository's own (judged on its adoption status only)", ADOPT_ACTION)


def _own(ctx: Context) -> FleetGateRow:
    repo, fleet_ = ctx.repo, fleet(ctx)
    config = reads.own_config(ctx.repo_root)
    ready = readiness(ledger_fault(repo, config, fleet_), OWN_SCRIPT, lambda: reads.adoption(ctx, repo, None, reads.LOOKBACK),
                      fleet_)
    return grade(repo.rsplit("/", 1)[-1], reads.rotation(ctx, repo, None), ready)


def _consumer(ctx: Context, consumer: Consumer) -> FleetGateRow:
    repo, fleet_ = consumer.repo, fleet(ctx)
    runner = owner_runner(ctx.repo.split("/", 1)[0], repo)
    config = reads.consumer_config(ctx, repo)
    ready = readiness(ledger_fault(repo, config, fleet_), version_fault(config, fleet_),
                      lambda: reads.adoption(ctx, repo, runner, reads.LOOKBACK if own_script(config) else 0), fleet_)
    return grade(repo.rsplit("/", 1)[-1], reads.rotation(ctx, repo, runner), ready)


def _not_adopted(consumer: Consumer) -> FleetGateRow:
    name = consumer.repo.rsplit("/", 1)[-1]
    return FleetGateRow(f"{ROW}/{name}", SECTION, Status.UNMEASURED,
                        f"{consumer.repo} has not adopted hstack yet (`adopted: false`): nothing to grade, not ready",
                        TARGET, (), "drop `adopted: false` from its check_platform.consumers entry once its adoption "
                        "PR merges", rotation_has_claude=None, ready=False)


def _guarded(name: str, build: Callable[[], FleetGateRow]) -> FleetGateRow:
    """ANY failed read is UNKNOWN, and a repository that cannot be read is never counted safe or ready."""
    try:
        return build()
    except Exception as exc:  # reported loudly as an UNKNOWN row, never swallowed
        row = unknown_row(f"{ROW}/{name}", SECTION, TARGET, exc)
        return FleetGateRow(row.id, SECTION, row.status, row.value, TARGET, (), row.action,
                            rotation_has_claude=None, ready=False)


def collect(ctx: Context) -> list[Row]:
    """One NA row outside LIST mode (an empty section reads UNKNOWN: it proved nothing); in it, the board's own
    repository first, then each listed consumer."""
    if not ctx.board.consumers:
        return [Row(ROW, SECTION, Status.NA, "check_platform.consumers lists no repository: the board that lists the "
                    "fleet grades this one", "no target outside LIST mode")]
    rows: list[Row] = [_guarded(ctx.repo.rsplit("/", 1)[-1], lambda: _own(ctx))]
    for consumer in ctx.board.consumers:
        name = consumer.repo.rsplit("/", 1)[-1]
        rows.append(_not_adopted(consumer) if not consumer.adopted
                    else _guarded(name, partial(_consumer, ctx, consumer)))
    return rows
