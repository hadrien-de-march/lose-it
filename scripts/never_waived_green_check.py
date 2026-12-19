#!/usr/bin/env python3
"""Refuse a merge whose EXACT head has no green verdict for a never-waived check.

Run by ``pre-merge-checks.d/never-waived-green.sh``, which
``guarded-gh-pr-merge.sh`` executes LAST on EVERY merge route with no waiver
input, for every name in the base branch's ``merge_gate.never_waived_checks``.
There is no flag and no environment variable here that skips a check.

Ported from QTP's ``quality_green_check.py`` (QTP operator ruling 2026-09-25:
``quality`` is a required pre-merge check that is NEVER waived -- not by a
focus window, not by a MEDIUM/ultramerge deferral, not by any
``*_TESTS_GREEN_*`` knob) and generalised from one hard-coded lane to the
knob's list.

WHAT COUNTS AS THE VERDICT for a check ``N``. Every GitHub Actions check run on
the exact head whose name is ``N`` or its ``N (<shard>)`` matrix spelling (also
under the declared-execution caller prefix, hstack#2748), and
whose workflow run was triggered by ``pull_request``:

* ``skipped`` rows are NOT verdicts and are ignored. A title/body-only
  ``edited`` event starts a run whose every job skips; it must not mask the
  real verdict an earlier run produced.
* Per distinct row name (each matrix shard separately), the NEWEST non-skipped
  row (highest check-run id) decides, and it must be ``completed``/``success``.
  A newer red beats an older green: a PR run tests the merge ref, which moves
  as the base advances, so the newest run describes the merge being made.
* ``cancelled`` is NOT green: neither a fail-fast restamp of a real failure nor
  a superseded run proves the head clean. The refusal names the job to rerun.
* No verdict at all is MISSING and refuses: an absent check is not green.

A same-named check from another app (not ``github-actions``) or from a run of
another event (``push``, ``workflow_dispatch``) neither satisfies nor vetoes it.

Exit codes: 0 green; 1 refused (red, cancelled, in progress or missing);
2 the verdict could not be READ (API failure, unparseable row) -- which is not
the same as green and also refuses.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

EXIT_GREEN: Final = 0
EXIT_REFUSED: Final = 1
EXIT_UNREADABLE: Final = 2

PR_EVENT: Final = "pull_request"
_ACTIONS_APP_SLUG: Final = "github-actions"
_DETAILS_URL: Final = re.compile(r"/actions/runs/(?P<run>\d+)/job/(?P<job>\d+)")
_RULE: Final = (
    "merge_gate.never_waived_checks: a never-waived check must be green on the exact head "
    "on EVERY merge route -- no focus window, deferral or waiver knob reaches it."
)


class VerdictUnreadableError(RuntimeError):
    """The verdict could not be read. Never folded into green OR red."""


@dataclass(frozen=True)
class CheckRow:
    """One check run on the head, with the workflow run it belongs to."""

    name: str
    check_run_id: int
    status: str
    conclusion: str | None
    run_id: int
    job_id: int
    event: str
    html_url: str


@dataclass(frozen=True)
class Verdict:
    code: int
    message: str


GhApi = Callable[[list[str]], str]


def _gh_api(args: list[str]) -> str:
    """Run ``gh api <args>`` and return stdout, or raise naming the call."""
    proc = subprocess.run(["gh", "api", *args], capture_output=True, text=True, check=False, timeout=120)
    if proc.returncode != 0:
        raise VerdictUnreadableError(
            f"`gh api {' '.join(args)}` exited {proc.returncode}: {proc.stderr.strip() or '<no stderr>'}"
        )
    return proc.stdout


#: hstack#2748: a declared execution-graph job reports as "<caller> / <check_name>";
#: the SAME prefix as ``tests_green_predicate.EXECUTION_CALLER_PREFIX`` (test-pinned).
EXECUTION_CALLER_PREFIX: Final = "declared pr lane execution / "


def lane_matches(name: str, lane: str) -> bool:
    """``name`` is ``lane`` or its ``<lane> (<shard>)`` matrix spelling (the knob grammar).

    A name carrying ``EXECUTION_CALLER_PREFIX`` is also read without it, so a
    graph job declared with ``check_name: <lane>`` satisfies ``<lane>``.
    """
    normalized, wanted = name.strip().lower(), lane.strip().lower()
    candidates = [normalized]
    if normalized.startswith(EXECUTION_CALLER_PREFIX):
        candidates.append(normalized[len(EXECUTION_CALLER_PREFIX):])
    return any(item == wanted or item.startswith(wanted + " (") for item in candidates)


def _as_str(row: dict[str, object], key: str, where: str) -> str:
    value = row.get(key)
    if not isinstance(value, str):
        raise VerdictUnreadableError(f"{where}: field {key!r} is {value!r}, expected a string")
    return value


def _as_int(row: dict[str, object], key: str, where: str) -> int:
    value = row.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise VerdictUnreadableError(f"{where}: field {key!r} is {value!r}, expected an integer")
    return value


def _load_object(text: str, where: str) -> dict[str, object]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise VerdictUnreadableError(f"{where}: not JSON ({exc}): {text[:200]!r}") from exc
    if not isinstance(payload, dict):
        raise VerdictUnreadableError(f"{where}: expected a JSON object, got {type(payload).__name__}")
    return payload


def _list_check_runs(repo: str, head_sha: str, gh_api: GhApi) -> list[dict[str, object]]:
    """Every check run on the head, as raw JSON objects (all attempts)."""
    listing = gh_api(
        [
            "--paginate",
            f"repos/{repo}/commits/{head_sha}/check-runs?filter=all&per_page=100",
            "--jq",
            ".check_runs[] | tojson",
        ]
    )
    where = f"a check run listed for {head_sha}"
    return [_load_object(line, where) for line in listing.splitlines() if line.strip()]


def _is_actions_row(raw: dict[str, object]) -> bool:
    app = raw.get("app")
    return isinstance(app, dict) and app.get("slug") == _ACTIONS_APP_SLUG


def _run_and_job(check_run_id: int, raw: dict[str, object]) -> tuple[int, int]:
    details_url = _as_str(raw, "details_url", f"check run {check_run_id}")
    match = _DETAILS_URL.search(details_url)
    if match is None:
        raise VerdictUnreadableError(
            f"check run {check_run_id}: details_url {details_url!r} names no actions run/job, "
            "so the event that produced it cannot be proven"
        )
    return int(match.group("run")), int(match.group("job"))


def _run_event(repo: str, run_id: int, check_run_id: int, gh_api: GhApi) -> str:
    where = f"actions run {run_id} (check run {check_run_id})"
    run = _load_object(gh_api([f"repos/{repo}/actions/runs/{run_id}"]), where)
    return _as_str(run, "event", where)


def _conclusion(check_run_id: int, raw: dict[str, object]) -> str | None:
    conclusion = raw.get("conclusion")
    if conclusion is not None and not isinstance(conclusion, str):
        raise VerdictUnreadableError(f"check run {check_run_id}: conclusion is {conclusion!r}")
    return conclusion


def _row(raw: dict[str, object], event: str, run_id: int, job_id: int) -> CheckRow:
    check_run_id = _as_int(raw, "id", "a check run")
    where = f"check run {check_run_id}"
    return CheckRow(
        name=_as_str(raw, "name", where),
        check_run_id=check_run_id,
        status=_as_str(raw, "status", where),
        conclusion=_conclusion(check_run_id, raw),
        run_id=run_id,
        job_id=job_id,
        event=event,
        html_url=_as_str(raw, "html_url", where),
    )


def fetch_rows(repo: str, head_sha: str, lanes: Sequence[str], gh_api: GhApi = _gh_api) -> list[CheckRow]:
    """Every github-actions check run on ``head_sha`` matching one of ``lanes``, with its event."""
    rows: list[CheckRow] = []
    events: dict[int, str] = {}
    for raw in _list_check_runs(repo, head_sha, gh_api):
        name = _as_str(raw, "name", f"a check run listed for {head_sha}")
        if not _is_actions_row(raw) or not any(lane_matches(name, lane) for lane in lanes):
            continue
        check_run_id = _as_int(raw, "id", f"check run {name!r}")
        run_id, job_id = _run_and_job(check_run_id, raw)
        if run_id not in events:
            events[run_id] = _run_event(repo, run_id, check_run_id, gh_api)
        rows.append(_row(raw, events[run_id], run_id, job_id))
    return rows


def _missing(lane: str, subject: str, skipped: int) -> Verdict:
    return Verdict(
        EXIT_REFUSED,
        f"REFUSED: {subject} carries NO `{lane}` verdict from a {PR_EVENT} run "
        f"({skipped} skipped row(s) ignored). {_RULE} Wait for this head's CI run to "
        "schedule it; a head whose only run skipped it needs a FRESH run (a real push, "
        "never an empty commit).",
    )


def _judge_newest(newest: CheckRow, *, repo: str, subject: str) -> Verdict:
    rerun = f"gh run rerun --job {newest.job_id} --repo {repo}"
    label = f"`{newest.name}` on {subject}"
    if newest.status != "completed":
        return Verdict(EXIT_REFUSED, f"REFUSED: {label} is still {newest.status} ({newest.html_url}). {_RULE}")
    if newest.conclusion == "success":
        return Verdict(EXIT_GREEN, f"never-waived-green: {label} is green (check run {newest.check_run_id}).")
    if newest.conclusion == "cancelled":
        return Verdict(
            EXIT_REFUSED,
            f"REFUSED: the newest verdict of {label} is CANCELLED ({newest.html_url}) -- a fail-fast "
            f"restamp of a real failure or a superseded run; neither proves the head. {_RULE} "
            f"Rerun exactly that job: {rerun}",
        )
    return Verdict(
        EXIT_REFUSED,
        f"REFUSED: {label} is RED: conclusion={newest.conclusion!r} ({newest.html_url}). {_RULE} "
        f"Fix the failure and push; to retry a flake: {rerun}",
    )


def decide_lane(rows: Sequence[CheckRow], lane: str, *, repo: str, subject: str) -> list[Verdict]:
    """One verdict per distinct row name of ``lane`` (each shard separately), or MISSING."""
    pr_rows = [row for row in rows if lane_matches(row.name, lane) and row.event == PR_EVENT]
    verdicts = [row for row in pr_rows if row.conclusion != "skipped"]
    if not verdicts:
        return [_missing(lane, subject, len(pr_rows))]
    newest: dict[str, CheckRow] = {}
    for row in verdicts:
        current = newest.get(row.name)
        if current is None or row.check_run_id > current.check_run_id:
            newest[row.name] = row
    return [_judge_newest(newest[name], repo=repo, subject=subject) for name in sorted(newest)]


def decide(rows: Sequence[CheckRow], lanes: Sequence[str], *, repo: str, pr: int, head_sha: str) -> Verdict:
    """Green only when every lane's every shard is green; else the FIRST refusal, all named."""
    subject = f"PR #{pr} head {head_sha}"
    verdicts = [verdict for lane in lanes for verdict in decide_lane(rows, lane, repo=repo, subject=subject)]
    refusals = [verdict for verdict in verdicts if verdict.code != EXIT_GREEN]
    if not refusals:
        return Verdict(EXIT_GREEN, "\n".join(verdict.message for verdict in verdicts))
    return Verdict(EXIT_REFUSED, "\n".join(verdict.message for verdict in refusals))


def run_gate(repo: str, pr: int, head_sha: str, lanes: Sequence[str], gh_api: GhApi = _gh_api) -> Verdict:
    """Fetch and decide; an unreadable verdict is exit 2, never green."""
    try:
        rows = fetch_rows(repo, head_sha, lanes, gh_api)
    except (VerdictUnreadableError, subprocess.TimeoutExpired) as exc:
        return Verdict(
            EXIT_UNREADABLE,
            f"REFUSED: could not READ the never-waived verdicts for PR #{pr} head {head_sha}: {exc}. "
            "Unreadable is not green; retry once the API answers.",
        )
    return decide(rows, lanes, repo=repo, pr=pr, head_sha=head_sha)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head", required=True, help="the validated 40-hex head SHA")
    parser.add_argument("--check", action="append", required=True, help="a never-waived check name (repeatable)")
    args = parser.parse_args(argv)
    head = str(args.head)
    if re.fullmatch(r"[0-9a-f]{40}", head) is None:
        print(f"REFUSED: --head {head!r} is not a full 40-hex SHA", file=sys.stderr)
        return EXIT_UNREADABLE
    lanes = [lane.strip() for lane in args.check if lane.strip()]
    if not lanes:
        print("REFUSED: no non-empty --check name was given", file=sys.stderr)
        return EXIT_UNREADABLE
    verdict = run_gate(str(args.repo), int(args.pr), head, lanes)
    print(verdict.message, file=sys.stderr)
    return verdict.code


if __name__ == "__main__":
    raise SystemExit(main())
