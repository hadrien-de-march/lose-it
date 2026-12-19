#!/usr/bin/env python3
"""Reserve one slot of a founders' approval before an agent review uses a Claude reviewer rung.

Founders' decisions, 2026-12-16 (hstack#6573): every Claude rung runs only with the founders' approval, 20
reviews per approval, the 21st needing a new approval even when reviews race; one fleet ledger; an approval
is a GitHub comment by the founders' account; an unreadable ledger fails closed. Design:
``docs/plans/2026-12-16-claude-review-budget.md``, "1. The ledger" and "2. The ledger token". It mirrors
``codex_weekly_headroom.py``: a sibling helper, standard library only, asked before a rung is invoked.

Subcommands:

* ``claim``: hold ONE slot for this review run (a second Claude rung of the same run reuses it). Exit 0, the
  slot is held: ``grant #<issue> approval <comment id> slot <k> of <size>``. Exit 10, no approval has
  reviews left: one request is open and lists this review. Exit 11, unprovable: the rung must not run.
* ``settle``: mark the claim with the review's outcome; ``released:<reason>`` gives the slot back. The state
  file records ``release_pending`` before the label is deleted: a release whose result is unknown is never
  retried by label name (another review may hold that label by then), it is exit 11 until reconciled.
* ``report``: read-only JSON of the grants, the claims per rung over a window, and the open request.
* ``probe``: the one write check of the release row: create a label, require GitHub to refuse a duplicate,
  delete it.

Any other exit is a refusal too. There is no bypass: every failure is exit 11 with a one-line cause ending
in ``[cause_code]`` on stderr (stdout carries only a held line, a no-approval line, a settle line
(``claim ... settled ...`` or ``nothing held ...``), a report or a probe PASS).
The state file (``--state-file``) remembers this run's answer, so a later rung of the same run makes
no call.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_review_grants_flows as flows  # noqa: E402
import claude_review_grants_rules as rules  # noqa: E402
from claude_review_grants_ledger import Api, GhApi, Unprovable, ledger_token, valid_repo  # noqa: E402

EXIT_HELD = 0
EXIT_NO_APPROVAL = 10
EXIT_UNPROVABLE = 11
MakeApi = Callable[[str | None, float], Api]
_NO_SAVE = ("state_unreadable", "state_other_run")
RELEASE_PENDING = "release_pending"


@dataclass(frozen=True)
class Context:
    """What a subcommand needs besides its arguments: the transport factory, environment, home and clock."""

    make_api: MakeApi
    environ: Mapping[str, str]
    home: Path
    now: datetime

    def api(self, ledger: str, repo: str, timeout: float) -> Api:
        """The transport for ``ledger``, holding its token in the child environment only."""
        return self.make_api(ledger_token(ledger, repo, self.environ, self.home), timeout)


def _repo(text: str) -> str:
    if not valid_repo(text):
        raise argparse.ArgumentTypeError(f"{text!r} is not owner/name")
    return text


def _positive(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a positive integer")
    return int(text)


def _pattern(regex: str) -> Callable[[str], str]:
    def check(text: str) -> str:
        if not re.fullmatch(regex, text):
            raise argparse.ArgumentTypeError(f"{text!r} does not match {regex}")
        return text
    return check


def _outcome(text: str) -> str:
    if not rules.valid_outcome(text):
        raise argparse.ArgumentTypeError(f"{text!r} is not verdict:<V>, no-verdict or released:<reason>")
    return text


def _claim_args(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("--ledger-repo", type=_repo, required=True)
    sub.add_argument("--repo", type=_repo, required=True, help="the reviewed repository (owner/name)")
    for name in ("--pr", "--run", "--attempt", "--job", "--max-reviews"):
        sub.add_argument(name, type=_positive, required=True)
    sub.add_argument("--head", type=_pattern(r"[0-9a-f]{7,64}"), required=True)
    sub.add_argument("--rung", type=_pattern(r"[a-z][a-z0-9_-]{0,31}"), required=True)
    sub.add_argument("--state-file", type=Path, required=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--timeout", type=float, default=30.0, help="seconds per GitHub call")
    subs = parser.add_subparsers(dest="command", required=True)
    _claim_args(subs.add_parser("claim", help="hold one slot for this review run"))
    settle = subs.add_parser("settle", help="mark the claim with the review's outcome")
    settle.add_argument("--state-file", type=Path, required=True)
    settle.add_argument("--outcome", type=_outcome, required=True)
    settle.add_argument("--rungs", type=_pattern(r"[a-z0-9_,-]*"), default=None,
                        help="the rungs invoked (default: the rungs claimed)")
    report = subs.add_parser("report", help="read-only JSON report of the ledger")
    probe = subs.add_parser("probe", help="prove the token and the atomic duplicate refusal on the ledger")
    for sub in (report, probe):
        sub.add_argument("--ledger-repo", type=_repo, required=True)
        sub.add_argument("--repo", type=_repo, default="", help="the job's repository (own-ledger token)")
    report.add_argument("--hours", type=float, default=24.0)
    report.add_argument("--max-reviews", type=_positive, required=True)
    report.add_argument("--format", choices=("json",), default="json")
    probe.add_argument("--probe-id", default="")
    return parser


def load_state(path: Path) -> dict[str, object] | None:
    """This run's remembered answer; None when there is none yet."""
    if not path.exists():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Unprovable("state_unreadable", f"state file {path} cannot be read: {type(exc).__name__}") from None
    if not isinstance(loaded, dict):
        raise Unprovable("state_unreadable", f"state file {path} holds no object")
    return loaded


def save_state(path: Path, state: Mapping[str, object]) -> None:
    """Write the state file atomically (temporary file, then rename)."""
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise Unprovable("state_unwritable", f"state file {path} cannot be written: {exc.strerror}") from None


def _key(args: argparse.Namespace) -> rules.ReviewKey:
    return rules.ReviewKey(args.repo, args.pr, args.head, args.run, args.attempt, args.job)


def _key_from_state(state: Mapping[str, object]) -> rules.ReviewKey:
    review = state.get("review")
    if not isinstance(review, dict) or not all(isinstance(review.get(n), str) for n in rules.MARKER_FIELDS["waiting"]):
        raise Unprovable("state_unreadable", "state file names no review")
    numbers = [str(review[n]) for n in ("pr", "run", "attempt", "job")]
    if not all(n.isdigit() for n in numbers):
        raise Unprovable("state_unreadable", "state file review numbers are not integers")
    pr, run, attempt, job = (int(n) for n in numbers)
    return rules.ReviewKey(str(review["repo"]), pr, str(review["head"]), run, attempt, job)


def _finish(path: Path, base: Mapping[str, object], payload: Mapping[str, object], code: int) -> int:
    try:
        save_state(path, {**base, **payload})
    except Unprovable as exc:
        print(f"{payload.get('line')}; the rung must not run: {exc}", file=sys.stderr)
        return EXIT_UNPROVABLE
    print(payload["line"], file=sys.stderr if code == EXIT_UNPROVABLE else sys.stdout)
    return code


def _held_payload(held: flows.Held, rung: str) -> dict[str, object]:
    line = f"grant #{held.grant} approval {held.approval} slot {held.slot} of {held.size}"
    return {"result": "held", "line": line, "grant": held.grant, "approval": held.approval, "slot": held.slot,
            "size": held.size, "claim": held.claim, "label": held.label, "rungs": [rung]}


def _replay(path: Path, state: dict[str, object], base: Mapping[str, object], rung: str) -> int:
    if state.get("ledger") != base["ledger"] or state.get("review") != base["review"]:
        raise Unprovable("state_other_run", f"state file {path} belongs to another review run or ledger")
    result, line = state.get("result"), str(state.get("line", ""))
    if result == "held":
        rungs = state.get("rungs")
        rungs = list(rungs) if isinstance(rungs, list) else []
        if rung not in rungs:
            return _finish(path, state, {"rungs": [*rungs, rung], "line": line}, EXIT_HELD)
        print(line)
        return EXIT_HELD
    if result == "no_approval":
        print(line)
        return EXIT_NO_APPROVAL
    if result != "unprovable" or not line:
        # A settled or pending release keeps the held line in its state: never replay it as a refusal.
        cause = RELEASE_PENDING if result == RELEASE_PENDING else f"state_{result}"
        line = f"state file {path} records {result!r} [{cause}]"
    print(line, file=sys.stderr)
    return EXIT_UNPROVABLE


def _cmd_claim(args: argparse.Namespace, ctx: Context) -> int:
    key = _key(args)
    base: dict[str, object] = {"version": 1, "ledger": args.ledger_repo, "review": rules.review_fields(key)}
    try:
        state = load_state(args.state_file)
        if state is not None:
            return _replay(args.state_file, state, base, args.rung)
        api = ctx.api(args.ledger_repo, args.repo, args.timeout)
        held = flows.reserve(api, args.ledger_repo, key, args.rung, args.max_reviews)
        if held is not None:
            return _finish(args.state_file, base, _held_payload(held, args.rung), EXIT_HELD)
        url = flows.ensure_request(api, args.ledger_repo, key, args.max_reviews)
        line = f"no approval has reviews left; request {url}"
        return _finish(args.state_file, base, {"result": "no_approval", "line": line}, EXIT_NO_APPROVAL)
    except Unprovable as exc:
        if exc.cause not in _NO_SAVE:
            payload = {"result": "unprovable", "line": str(exc), "cause": exc.cause}
            _finish(args.state_file, base, payload, EXIT_UNPROVABLE)
        else:
            print(exc, file=sys.stderr)
        return EXIT_UNPROVABLE


def _held_from_state(state: Mapping[str, object]) -> flows.Held:
    values = [state.get(name) for name in ("grant", "approval", "slot", "size", "claim")]
    label = state.get("label")
    if not all(isinstance(v, int) for v in values) or not isinstance(label, str):
        raise Unprovable("state_unreadable", "state file holds no complete slot")
    grant, approval, slot, size, claim = (int(str(v)) for v in values)
    return flows.Held(grant, approval, slot, size, claim, label)


def _settle_held(args: argparse.Namespace, ctx: Context, state: dict[str, object]) -> flows.Held:
    key, held, ledger = _key_from_state(state), _held_from_state(state), str(state.get("ledger"))
    claimed = state.get("rungs")
    default = [str(rung) for rung in claimed] if isinstance(claimed, list) else []
    rungs = args.rungs.split(",") if args.rungs is not None else default
    releasing = args.outcome.startswith("released:")
    api = ctx.api(ledger, key.repo, args.timeout)  # a local token failure leaves the slot held and retryable
    if releasing:
        save_state(args.state_file, {**state, "result": RELEASE_PENDING, "outcome": args.outcome})
    try:
        flows.settle(api, ledger, held, key, args.outcome, [r for r in rungs if r])
    except Unprovable as exc:
        if releasing and exc.cause == "settle_failed":
            # The claim edit failed before any DELETE was sent: the label is untouched and still this run's.
            save_state(args.state_file, state)
        raise
    save_state(args.state_file, {**state, "result": "settled", "outcome": args.outcome})
    return held


def _cmd_settle(args: argparse.Namespace, ctx: Context) -> int:
    try:
        state = load_state(args.state_file)
        if state is not None and state.get("result") == RELEASE_PENDING:
            detail = (f"state file {args.state_file}: the release of label {state.get('label')} was sent and its "
                      "result is unknown; it is never retried by name, since another review may hold that label "
                      "now: reconcile the claim and the label by hand")
            raise Unprovable(RELEASE_PENDING, detail)
        if state is None or state.get("result") != "held":
            found = "absent" if state is None else state.get("result")
            print(f"nothing held in {args.state_file} ({found}); nothing to settle")
            return 0
        held = _settle_held(args, ctx, state)
    except Unprovable as exc:
        print(exc, file=sys.stderr)
        return EXIT_UNPROVABLE
    print(f"claim {held.claim} settled {args.outcome} (slot {held.slot} of approval {held.approval})")
    return 0


def _cmd_report(args: argparse.Namespace, ctx: Context) -> int:
    try:
        api = ctx.api(args.ledger_repo, args.repo, args.timeout)
        print(json.dumps(flows.report(api, args.ledger_repo, args.max_reviews, ctx.now, args.hours), indent=2))
    except Unprovable as exc:
        print(exc, file=sys.stderr)
        return EXIT_UNPROVABLE
    return 0


def _cmd_probe(args: argparse.Namespace, ctx: Context) -> int:
    ident = re.sub(r"[^A-Za-z0-9]", "", args.probe_id or ctx.environ.get("GITHUB_RUN_ID", "") or socket.gethostname())
    name = f"crg-probe-{ident[:20] or 'host'}-{ctx.now.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    try:
        ok, line = flows.probe(ctx.api(args.ledger_repo, args.repo, args.timeout), args.ledger_repo, name)
    except Unprovable as exc:
        ok, line = False, f"FAIL token: {exc}"
    print(line, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else EXIT_UNPROVABLE


def main(
    argv: list[str] | None = None, *, make_api: MakeApi = GhApi,
    environ: Mapping[str, str] | None = None, home: Path | None = None, now: datetime | None = None,
) -> int:
    """Run one subcommand; see the module docstring for the exit codes."""
    args = _parser().parse_args(argv)
    ctx = Context(make_api, os.environ if environ is None else environ, home or Path.home(), now or datetime.now(UTC))
    handlers = {"claim": _cmd_claim, "settle": _cmd_settle, "report": _cmd_report, "probe": _cmd_probe}
    return handlers[args.command](args, ctx)


if __name__ == "__main__":
    sys.exit(main())
