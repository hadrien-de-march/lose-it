#!/usr/bin/env python3
"""Refuse a merge whose head lacks a green FOCUS-SHED check -- unless focus shed it.

Run by ``pre-merge-checks.d/focus-shed-green.sh`` (``guarded-gh-pr-merge.sh``
runs it LAST on EVERY merge route, with no waiver input) and by
``pr-merge-preflight.sh``, for every name in the BASE branch's
``merge_gate.focus_shed_checks``.

A focus-shed check is required per merge unless the base fast_platform rule
sheds it. Timed-window variables and status output are ignored.

THE ORDER:

1. **The rule half.** Resolve the PR's base configuration. With the rule on,
   focus-shed checks pass without querying the lanes. With the rule off,
   require lane evidence. An unreadable base refuses.
2. **The lane half**, per check ``N`` -- rows named ``N`` or ``N (<shard>)``
   from a github-actions ``pull_request`` run on the exact head:

   * none at all -> MISSING, refused;
   * any non-skipped row -> the run holding the NEWEST such row decides, and
     EVERY shard of that run (skipped ones included) must have its newest row
     ``completed``/``success``. Red, cancelled, queued or in progress refuses,
     naming the row and the rerun; a SKIPPED shard beside shards that ran is
     refused too -- a sibling shard's success is no proof that this shard
     needed no testing, and the selector's "nothing selected" proof covers a
     whole lane, never one shard of it;
   * every row skipped -> the skip must be PROVEN to be the selector's own
     "nothing selected" answer: in the run holding the newest skipped row,
     exactly one check run carries annotation(s) titled ``N-selection``, it
     completed ``success``, and its messages are exactly
     ``["run_<n>=false"]`` (``n`` = ``N`` with ``-`` as ``_``). A skip from a
     shed graph, a failed selector, or a run without the annotation is refused.

Exit codes: 0 green, provably not selected, or shed; 1 refused; 2 the verdict
could not be READ (API failure, unparseable row) -- which also refuses.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

import never_waived_green_check as nwg  # noqa: E402
from fast_platform_rule import enabled as rule_enabled  # noqa: E402

EXIT_GREEN: Final = 0
EXIT_REFUSED: Final = 1
EXIT_UNREADABLE: Final = 2
_RULE: Final = (
    "merge_gate.focus_shed_checks: this check is REQUIRED on every merge route; only the base "
    "fast_platform rule, which sheds the lane, lets a head merge without it."
)

GhApi = Callable[[list[str]], str]


@dataclass(frozen=True)
class Verdict:
    code: int
    message: str


def _newest(rows: Sequence[nwg.CheckRow]) -> nwg.CheckRow:
    return max(rows, key=lambda row: row.check_run_id)


def judge_run(rows: Sequence[nwg.CheckRow], *, repo: str, subject: str) -> Verdict:
    """Every shard's newest row in the deciding run must be completed/success."""
    per_shard: dict[str, nwg.CheckRow] = {}
    for row in rows:
        if row.name not in per_shard or row.check_run_id > per_shard[row.name].check_run_id:
            per_shard[row.name] = row
    for row in sorted(per_shard.values(), key=lambda r: r.name):
        if row.conclusion == "skipped":
            return Verdict(
                EXIT_REFUSED,
                f"REFUSED: `{row.name}` on {subject} is SKIPPED in run {row.run_id} while other shards of that "
                f"run ran ({row.html_url}); a sibling shard's success does not prove this shard needed no "
                f"testing. {_RULE} Re-run this head's CI.",
            )
        verdict = nwg._judge_newest(row, repo=repo, subject=subject)
        if verdict.code != EXIT_GREEN:
            return Verdict(EXIT_REFUSED, verdict.message.replace(nwg._RULE, _RULE))
    names = ", ".join(sorted(per_shard))
    return Verdict(EXIT_GREEN, f"focus-shed-green: {names} green on {subject} (run {rows[0].run_id}).")


def selection_annotation(lane: str) -> tuple[str, str]:
    """(title, not-selected message) the lane's selector publishes."""
    return f"{lane}-selection", f"run_{lane.replace('-', '_')}=false"


def _selection_carriers(
    repo: str, head_sha: str, run_id: int, title: str, gh_api: GhApi
) -> list[tuple[dict[str, object], list[str]]]:
    """Check runs of ``run_id`` on the head carrying ``title`` annotations, with their messages."""
    carriers: list[tuple[dict[str, object], list[str]]] = []
    for raw in nwg._list_check_runs(repo, head_sha, gh_api):
        # Only a GitHub Actions job can be the selector; a third-party check has
        # no Actions run/job in its details URL and is not a proof carrier.
        if not nwg._is_actions_row(raw):
            continue
        check_run_id = nwg._as_int(raw, "id", "a check run")
        output = raw.get("output")
        count = output.get("annotations_count") if isinstance(output, dict) else None
        if not isinstance(count, int) or count == 0 or nwg._run_and_job(check_run_id, raw)[0] != run_id:
            continue
        listing = gh_api(
            ["--paginate", f"repos/{repo}/check-runs/{check_run_id}/annotations?per_page=100", "--jq", ".[] | tojson"]
        )
        where = f"an annotation of check run {check_run_id}"
        annotations = [nwg._load_object(line, where) for line in listing.splitlines() if line.strip()]
        messages = [nwg._as_str(a, "message", where).strip() for a in annotations if a.get("title") == title]
        if messages:
            carriers.append((raw, messages))
    return carriers


def prove_not_selected(
    lane: str, skipped: Sequence[nwg.CheckRow], *, repo: str, head_sha: str, subject: str, gh_api: GhApi
) -> Verdict:
    """Every row of ``lane`` is skipped: green only with the selector's exact proof."""
    run_id = _newest(skipped).run_id
    title, message = selection_annotation(lane)
    unprovable = (
        f"REFUSED: every `{lane}` row on {subject} is SKIPPED and run {run_id} does not PROVE it was not selected"
    )
    carriers = _selection_carriers(repo, head_sha, run_id, title, gh_api)
    if len(carriers) != 1:
        return Verdict(
            EXIT_REFUSED,
            f"{unprovable}: {len(carriers)} check run(s) carry a `{title}` annotation (need exactly one). A skip "
            f"from a shed focus graph or a failed selector is not a selection. {_RULE} Re-run this head's CI.",
        )
    raw, messages = carriers[0]
    status, conclusion = raw.get("status"), raw.get("conclusion")
    if status != "completed" or conclusion != "success" or messages != [message]:
        return Verdict(
            EXIT_REFUSED,
            f"{unprovable}: the selector {raw.get('name')!r} is status={status!r} conclusion={conclusion!r} "
            f"with `{title}` {messages!r}, not exactly [{message!r}] ({raw.get('html_url')}). {_RULE}",
        )
    return Verdict(
        EXIT_GREEN,
        f"focus-shed-green: `{lane}` NOT SELECTED on {subject} -- {raw.get('name')!r} published {title}: {message}.",
    )


def decide_lane(
    lane: str, rows: Sequence[nwg.CheckRow], *, repo: str, head_sha: str, subject: str, gh_api: GhApi
) -> Verdict:
    """One lane's verdict (see the module docstring, step 2)."""
    pr_rows = [row for row in rows if nwg.lane_matches(row.name, lane) and row.event == nwg.PR_EVENT]
    if not pr_rows:
        return Verdict(
            EXIT_REFUSED,
            f"REFUSED: {subject} carries NO `{lane}` row from a {nwg.PR_EVENT} run. {_RULE} Wait for this "
            "head's CI to reach the lane.",
        )
    verdicts = [row for row in pr_rows if row.conclusion != "skipped"]
    if not verdicts:
        return prove_not_selected(lane, pr_rows, repo=repo, head_sha=head_sha, subject=subject, gh_api=gh_api)
    run_id = _newest(verdicts).run_id
    # ALL of the deciding run's rows, skipped shards included: filtering them
    # out here let one green shard pass a lane whose other shard skipped.
    return judge_run([row for row in pr_rows if row.run_id == run_id], repo=repo, subject=subject)


def run_gate(
    repo: str, pr: int, head_sha: str, lanes: Sequence[str], *, gh_api: GhApi, fast_platform: bool,
) -> Verdict:
    """The rule half first, then every lane; an unreadable verdict is exit 2, never green."""
    subject = f"PR #{pr} head {head_sha}"
    if fast_platform:
        return Verdict(EXIT_GREEN, "focus-shed-green: fast platform rule ON (.hstack.yaml); lanes not owed")
    why = "fast platform rule OFF (base .hstack.yaml)"
    try:
        rows = nwg.fetch_rows(repo, head_sha, lanes, gh_api)
        verdicts = [
            decide_lane(lane, rows, repo=repo, head_sha=head_sha, subject=subject, gh_api=gh_api) for lane in lanes
        ]
    except (nwg.VerdictUnreadableError, subprocess.TimeoutExpired) as exc:
        return Verdict(
            EXIT_UNREADABLE,
            f"REFUSED: could not READ the focus-shed verdicts for {subject}: {exc}. Unreadable is not green.",
        )
    refusals = [v for v in verdicts if v.code != EXIT_GREEN]
    header = f"focus-shed-green: {why} -- the lane(s) are REQUIRED."
    return Verdict(
        EXIT_REFUSED if refusals else EXIT_GREEN, "\n".join([header, *(v.message for v in refusals or verdicts)])
    )


def base_rule(repo: str, base: str, gh_api: GhApi) -> bool:
    """The base ref's rule for ``repo``, read through the API like the preflight, never from a local checkout.

    A base without .hstack.yaml (HTTP 404) has no rule; any other read or parse error is a loud refusal,
    never an implicit waiver.
    """
    source = f"{repo}@{base}:.hstack.yaml"
    try:
        text = gh_api(["-H", "Accept: application/vnd.github.raw", f"repos/{repo}/contents/.hstack.yaml?ref={base}"])
    except nwg.VerdictUnreadableError as exc:
        if "HTTP 404" not in str(exc):
            raise SystemExit(f"focus-shed-green: base rule unreadable from {source}: {exc}") from exc
        return False
    try:
        return rule_enabled(text, source)
    except ValueError as exc:
        raise SystemExit(f"focus-shed-green: base rule unreadable: {exc}") from exc


def main(argv: Sequence[str] | None = None, *, gh_api: GhApi | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head", required=True, help="the validated 40-hex head SHA")
    parser.add_argument("--base", required=True, help="the PR's base branch")
    parser.add_argument("--check", action="append", required=True, help="a focus-shed check name (repeatable)")
    args = parser.parse_args(argv)
    lanes = [lane.strip() for lane in args.check if lane.strip()]
    if re.fullmatch(r"[0-9a-f]{40}", str(args.head)) is None or not lanes:
        print(
            f"REFUSED: --head {args.head!r} is not a full 40-hex SHA, or no non-empty --check was given",
            file=sys.stderr,
        )
        return EXIT_UNREADABLE
    verdict = run_gate(
        str(args.repo), int(args.pr), str(args.head), lanes,
        gh_api=nwg._gh_api if gh_api is None else gh_api,
        fast_platform=base_rule(str(args.repo), str(args.base), nwg._gh_api if gh_api is None else gh_api),
    )  # fmt: skip
    print(verdict.message, file=sys.stderr)
    return verdict.code


if __name__ == "__main__":
    raise SystemExit(main())
