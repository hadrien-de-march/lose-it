"""Section ``reviewer_auth``: each reviewer's login on each review machine, and Codex's weekly allowance there.

WHY. A review asks its second reviewer only once the first one is used up, so a second reviewer that is signed out on
the machines that review shows in no review and in no job log until every review stops. These rows read what the
machines themselves last stated (``review_machine_readings``); they ask no machine and sign nobody in.

* ``reviewer_machine_logins``: FAIL when a configured reviewer is signed out on a review machine. UNMEASURED when a
  machine has no result younger than ``check_platform.review_logins_max_age_hours``, or its result does not prove a
  configured reviewer either way. UNKNOWN when a result, the alert issues or the reviewer order cannot be read. The
  newer of a machine's result and its alert issue counts.
* ``reviewer_codex_weekly_headroom``: WARN when a review machine's Codex account has no more left than its floor: the
  reviews then fall to the next reviewer until the reset, which nobody can repair. UNMEASURED when a machine has no
  young result with the figures, or their reset has passed since. UNKNOWN as above.

A known defect is never hidden by a missing reading: each row takes the worst of what it found and names all of it. A
repository that declares no review machine reads NA twice, with no GitHub call.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Final, NamedTuple

from check_platform import review_machine_readings as readings
from check_platform.context import Context, guarded
from check_platform.fleet_claude_gate_reads import rotation
from check_platform.review_machine_readings import OK, REFUSED, Machine, Said, Stored
from check_platform.reviewer_auth import SAFE_ACCOUNT, SAFE_HOST
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION: Final = "reviewer_auth"
PLACE: Final = 20
LOGINS: Final = "reviewer_machine_logins"
HEADROOM: Final = "reviewer_codex_weekly_headroom"
LOGINS_TARGET: Final = "every configured reviewer is signed in on every review machine, by a young result"
HEADROOM_TARGET: Final = "every review machine's Codex account has more of its weekly allowance left than its floor"
CODEX: Final = "codex"
#: The command that signs a reviewer in; another one, or a second account of these, is described in words.
SIGN_IN: Final = {CODEX: "codex login --device-auth", "grok": "grok login --device-code",
                  "claude": "claude setup-token"}
#: Worst first: the order the findings are named in, and the row's status is the first one's.
WORST: Final = (Status.FAIL, Status.UNKNOWN, Status.WARN, Status.UNMEASURED)


class Finding(NamedTuple):
    status: Status
    what: str
    do: str


@dataclass
class Seen:
    """Everything read once for both rows."""

    machines: list[Machine]
    #: The configured reviewers in order; those the machines name when the order could not be read.
    order: tuple[str, ...] = ()
    #: The machines with a young, readable result.
    stored: dict[str, Stored] = field(default_factory=dict)
    alerts: dict[tuple[str, str], Said] = field(default_factory=dict)
    #: Why a machine has no entry in ``stored``.
    gaps: list[Finding] = field(default_factory=list)
    #: The alert issues that could not be read, or all of them.
    unread: list[Finding] = field(default_factory=list)
    #: The reviewer order, when it could not be read.
    order_unread: list[Finding] = field(default_factory=list)


def _failed(exc: MeasureError) -> Finding:
    return Finding(Status.UNKNOWN, f"measurer failed: {exc.detail}", f"rerun `{exc.command}` and fix what it reports")


def _store_again(ctx: Context, machine: str) -> str:
    return (f"have {machine}'s login check store its result in {ctx.home / readings.FOLDER / machine}.json (format: "
            "docs/check_platform.md, section reviewer_auth)")


def _limit(ctx: Context) -> timedelta:
    return timedelta(hours=ctx.board.review_logins_max_age_hours)


def _read_stored(ctx: Context, seen: Seen) -> None:
    for machine in seen.machines:
        try:
            result = readings.stored(ctx, machine.name)
        except MeasureError as exc:
            seen.gaps.append(_failed(exc))
            continue
        if result is not None and ctx.now - result.taken <= _limit(ctx):
            seen.stored[machine.name] = result
            continue
        what = (f"{machine.name} has no stored result" if result is None else
                f"the result of {machine.name} is of {ctx.when(result.taken)}, over "
                f"{ctx.board.review_logins_max_age_hours} h old")
        seen.gaps.append(Finding(Status.UNMEASURED, what, _store_again(ctx, machine.name)))


def _read(ctx: Context, machines: list[Machine]) -> Seen:
    seen = Seen(machines)
    _read_stored(ctx, seen)
    unread: list[MeasureError] = []
    try:
        seen.alerts = _alerts(ctx, machines, unread)
    except MeasureError as exc:
        unread.append(exc)
    seen.unread += map(_failed, unread)
    try:
        seen.order = rotation(ctx, ctx.repo, None).names
    except MeasureError as exc:
        seen.order_unread.append(_failed(exc))
    named = [reviewer for result in seen.stored.values() for reviewer in result.said]
    seen.order = seen.order or tuple(dict.fromkeys([*named, *(reviewer for _, reviewer in seen.alerts)]))
    return seen


def _alerts(ctx: Context, machines: list[Machine], unread: list[MeasureError]) -> dict[tuple[str, str], Said]:
    """The alerts by machine. Two runners of one machine share its logins: the newest word is kept. A refusal stands
    until a newer word; a "signed in" as old as a result that no longer counts proves nothing."""
    kept = {(_machine_of(runner, machines), reviewer): said for (runner, reviewer), said
            in sorted(readings.alerts(ctx, unread).items(), key=lambda item: item[1].at)}
    return {key: said for key, said in kept.items() if said.state == REFUSED or ctx.now - said.at <= _limit(ctx)}


def _machine_of(runner: str, machines: list[Machine]) -> str:
    """The declared machine a runner stands on, by the longest name that starts it; else the runner itself."""
    owners = [m.name for m in machines if runner == m.name or runner.startswith(m.name + "-")]
    return max(owners, key=len) if owners else runner


def _sign_in(reviewer: str, name: str, machines: list[Machine]) -> str:
    """The command a person pastes, or where to run it when the host or the account is not declared plainly."""
    command = SIGN_IN.get(reviewer, f"the login command of {reviewer}")
    machine = next((m for m in machines if m.name == name), Machine(name))
    host, account = machine.host or "", machine.account or ""
    if reviewer in SIGN_IN and SAFE_HOST.fullmatch(host) and SAFE_ACCOUNT.fullmatch(account):
        return f"ssh -t {host} 'sudo -u {account} -H {command}'"
    return f"{command} (on {name}, as the account that runs its reviews)"


def _login_findings(ctx: Context, seen: Seen) -> Iterable[Finding]:
    """What is wrong with one configured reviewer on one machine, for each pair."""
    names = dict.fromkeys([*(m.name for m in seen.machines), *(name for name, _ in seen.alerts)])
    for name in names:
        for reviewer in seen.order:
            result, alert = seen.stored.get(name), seen.alerts.get((name, reviewer))
            said = result.said.get(reviewer) if result is not None else None
            said = readings.newest(said, alert) if alert is not None else said
            if said is not None and said.state == REFUSED:
                cause = f" ({said.cause})" if said.cause else ""
                yield Finding(Status.FAIL, f"{reviewer} is signed out on {name}{cause}",
                              f"operator sign-in (only a person can): {_sign_in(reviewer, name, seen.machines)}")
            elif result is not None and (said is None or said.state != OK):
                why = f" ({said.cause})" if said is not None and said.cause else ""
                yield Finding(Status.UNMEASURED, f"{reviewer} is not proven on {name}{why}",
                              f"{_store_again(ctx, name)}, with a definite state for {reviewer}")


def _row(rid: str, target: str, findings: Iterable[Finding], fine: str, evidence: tuple[str, ...]) -> Row:
    """PASS with ``fine`` when nothing was found; else the worst finding's status, every finding named worst first."""
    found = sorted(findings, key=lambda finding: WORST.index(finding.status))
    if not found:
        return Row(rid, SECTION, Status.PASS, fine[:VALUE_CHARS], target, evidence)
    return Row(rid, SECTION, found[0].status, "; ".join(f.what for f in found)[:VALUE_CHARS], target, evidence,
               "; ".join(dict.fromkeys(f.do for f in found)))


def _evidence(ctx: Context, seen: Seen) -> tuple[str, ...]:
    return tuple(str(ctx.home / readings.FOLDER / f"{machine.name}.json") for machine in seen.machines)


def logins_row(ctx: Context, seen: Seen) -> Row:
    oldest = min((result.taken for result in seen.stored.values()), default=ctx.now)
    fine = (f"{', '.join(seen.order)} signed in on {len(seen.stored)} of {len(seen.machines)} review machine(s); "
            f"oldest result {ctx.when(oldest)}")
    findings = [*seen.gaps, *seen.unread, *seen.order_unread, *_login_findings(ctx, seen)]
    evidence = (*_evidence(ctx, seen), readings.ISSUES_PATH.format(repo=ctx.repo))
    return _row(LOGINS, LOGINS_TARGET, findings, fine, evidence)


def _is_codex(reviewer: str) -> bool:
    return reviewer.rstrip("0123456789") == CODEX


def headroom_row(ctx: Context, seen: Seen) -> Row:
    """The Codex figures of each young result; a second Codex account (``codex2``) is graded beside the first."""
    accounts = [reviewer for reviewer in seen.order if _is_codex(reviewer)]
    if not accounts and not seen.order_unread:
        return Row(HEADROOM, SECTION, Status.NA, "codex is not a configured reviewer", HEADROOM_TARGET)
    findings, fine = [*seen.gaps, *(() if accounts else seen.order_unread)], []
    for name, result in seen.stored.items():
        for reviewer in accounts:
            said = result.said.get(reviewer)
            weekly = said.weekly if said is not None and said.state == OK else None
            if weekly is None or weekly.resets <= ctx.now:
                why = "no weekly figures" if weekly is None else "weekly figures of before their reset"
                findings.append(Finding(Status.UNMEASURED, f"{name} states {why} for {reviewer}",
                                        f"{_store_again(ctx, name)}, with the weekly figures of {reviewer}"))
                continue
            text = (f"{reviewer} on {name}: {max(0.0, 100 - weekly.used):.1f} % left, floor {weekly.floor:.1f} %, "
                    f"resets {ctx.when(weekly.resets)}")
            fine.append(text)
            if 100 - weekly.used <= weekly.floor:
                findings.append(Finding(Status.WARN, text, f"see on `{LOGINS}` that the next reviewer is signed in; "
                                        "Codex reviews again after the reset"))
    return _row(HEADROOM, HEADROOM_TARGET, findings, "; ".join(fine), _evidence(ctx, seen))


def _rows(ctx: Context) -> list[Row]:
    machines = readings.machines(ctx.repo_root)
    if not machines:
        none = ("no review machine is declared (.hstack.yaml: review_rung_auth.runner_hosts, or a guest box with role: "
                "review): nothing was read")
        return [Row(rid, SECTION, Status.NA, none, target)
                for rid, target in ((LOGINS, LOGINS_TARGET), (HEADROOM, HEADROOM_TARGET))]
    seen = _read(ctx, machines)
    return [logins_row(ctx, seen), headroom_row(ctx, seen)]


def collect(ctx: Context) -> list[Row]:
    return guarded(LOGINS, SECTION, LOGINS_TARGET, lambda: _rows(ctx))
