#!/usr/bin/env python3
"""List the dead branches of this repository on GitHub, and delete them once its owner said yes.

    python3 scripts/dead_branches.py                 what would go and what stays, by reason; deletes nothing
    python3 scripts/dead_branches.py --check         the same, after also asking GitHub about each branch
    python3 scripts/dead_branches.py --apply --decided <address of the DECIDED comment>
    python3 scripts/dead_branches.py --restore <record file> [--only <branch>] [--apply --decided <address>]

"Dead" is the rule of the board row ``github_branches`` (``github_growth_reads.dead_branches``): the tip is the head of
a closed or merged pull request, whose ``refs/pull/<N>/head`` keeps the commits, or it is a commit of the default
branch. The branches of ``github_growth.kept_branches`` in `.hstack.yaml` stay, whatever their tip.

A delete names the tip it expects. GitHub's ``updateRefs`` compares it in the same step and refuses the whole call when
one branch moved, so a push that lands between the question and the delete is never lost. Every branch is written to the
record file, on disk, before the call that deletes it (``dead_branches_record.py``). The first refusal ends the run.

The yes is a comment nobody edited, whose whole first line is ``DECIDED: delete the dead branches, at most <N>``
(``dead_branches_decision.py``). N counts every delete under that comment, by whatever run, folder or computer: the
count is the name of a tag on GitHub, ``dead-branches/c<id>/<count>``, which moves in the same all-or-nothing call as
the deletes, so no local file allows a delete. ``--restore --apply`` takes only the comment its record was made under.

Exit codes: 0 done, 1 stopped or refused (the message says why, and names the record), 2 wrong arguments.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy_evidence_config  # noqa: E402 - the scripts folder goes on the path first
from check_platform import cli, github_growth_config  # noqa: E402
from check_platform import config as board_config  # noqa: E402
from check_platform import github_growth_reads as reads  # noqa: E402
from check_platform.context import Context, GhReader, pinned_gh, state_dir  # noqa: E402
from check_platform.rows import MeasureError  # noqa: E402
from dead_branches_decision import YES_LINE, Decision, NoDecisionError, require_decision  # noqa: E402
from dead_branches_github import (  # noqa: E402
    HEADS,
    Ledger,
    part,
    question,
    read_ledger,
    repository,
    tip_of,
    update_refs,
    why_it_stays,
)
from dead_branches_record import NO_REF, Branch, Record, only_run, read_record  # noqa: E402

CALLER: Final = "dead-branches"
#: UNVALIDATED: branches in one question and in one delete; one refusal keeps the whole batch.
BATCH: Final = 20
#: UNVALIDATED: 60 branches a minute are 3 questions and 3 deletes a minute, about 360 calls an hour.
PER_MINUTE: Final = 60
KEPT: Final = "kept by name"
LOCAL_FOLDER: Final = "a local work folder has it checked out"
NOT_DEAD_OPEN: Final = "an open pull request uses it, or one opened during the listing"
NOT_DEAD_WORK: Final = "its tip is neither a pull request's head nor a commit of the default branch"


class StoppedError(RuntimeError):
    """The run ended before its last branch; the message names the cause."""


@dataclass(frozen=True)
class Plan:
    total: int
    go: tuple[Branch, ...]
    stays: Mapping[str, str]


@dataclass
class Asked:
    """What GitHub and this clone said: how many branches may go, why the others stay, which have a merged PR."""

    free: int = 0
    stays: dict[str, str] = field(default_factory=dict)
    merged: set[str] = field(default_factory=set)


def local_branches(ctx: Context) -> frozenset[str]:
    """Every branch a work folder of this clone holds: checked out, being rebased, or followed under another name."""
    listing = reads.git(ctx, "worktree", "list", "--porcelain").splitlines()
    held = {line.removeprefix("branch refs/heads/") for line in listing if line.startswith("branch refs/heads/")}
    common = Path(reads.git(ctx, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    for pattern in ("rebase-*/head-name", "worktrees/*/rebase-*/head-name"):
        held |= {path.read_text().strip().removeprefix("refs/heads/") for path in common.glob(pattern)}
    followed = reads.git(ctx, "for-each-ref", "--format=%(refname:lstrip=2)%09%(upstream:lstrip=3)", "refs/heads")
    pairs = (line.partition("\t") for line in followed.splitlines())
    return frozenset(held | {upstream for name, _, upstream in pairs if upstream and name in held})


def make_plan(ctx: Context, kept: Sequence[str] = (), limit: int | None = None) -> Plan:
    """``kept``: names, or shell patterns of names, that stay whatever their tip."""
    refs, dead, in_use = reads.list_dead(ctx)
    local = local_branches(ctx)
    go: list[Branch] = []
    stays: dict[str, str] = {}
    for name, tip in sorted(refs.heads.items()):
        pulls = tuple(sorted(refs.pulls.get(tip, ())))
        if name == refs.default or any(fnmatchcase(name, pattern) for pattern in kept):
            stays[name] = KEPT
        elif name not in dead:
            stays[name] = NOT_DEAD_OPEN if name in in_use or pulls else NOT_DEAD_WORK
        elif name in local:
            stays[name] = LOCAL_FOLDER
        elif limit is not None and len(go) >= limit:
            stays[name] = "past --limit"
        else:
            go.append(Branch(name, tip, pulls))
    return Plan(len(refs.heads), tuple(go), stays)


def ask(ctx: Context, batch: Sequence[Branch], asked: Asked) -> tuple[str, list[Branch]]:
    """The repository's id and the branches of ``batch`` that may go, asked of GitHub and of this clone now."""
    answer = repository(ctx, " ".join(question(index, branch) for index, branch in enumerate(batch)))
    local = local_branches(ctx)
    for index, branch in enumerate(batch):
        why = LOCAL_FOLDER if branch.branch in local else why_it_stays(answer, index, branch)
        if why is not None:
            asked.stays[branch.branch] = why
        elif any(part(answer[f"p{index}_{n}"], "state", branch.branch) == "MERGED" for n in branch.pulls):
            asked.merged.add(branch.branch)
    free = [branch for branch in batch if branch.branch not in asked.stays]
    return str(part(answer, "id", "the repository")), free


def batches(items: Sequence[Branch], per_minute: int, sleep: Callable[[float], None]) -> Iterator[Sequence[Branch]]:
    """``BATCH`` at a time (fewer at a slower pace), each started no sooner than ``per_minute`` allows."""
    size = min(BATCH, per_minute)
    for start in range(0, len(items), size):
        began = time.monotonic()
        yield items[start:start + size]
        if start + size < len(items):
            sleep(max(0.0, 60.0 * size / per_minute - (time.monotonic() - began)))


def check(ctx: Context, plan: Plan, per_minute: int) -> Asked:
    """Ask about every branch of the plan, unpaced, and delete nothing."""
    asked = Asked()
    try:
        for batch in batches(plan.go, per_minute, lambda _: None):
            asked.free += len(ask(ctx, batch, asked)[1])
    except MeasureError as exc:
        raise StoppedError(f"the check stopped, nothing was deleted: {exc}") from exc
    return asked


def delete(ctx: Context, plan: Plan, record: Record, ledger: Ledger, per_minute: int) -> Asked:
    """Ask about every branch of the plan and delete those nothing holds, with the decision's count in the same call."""
    asked = Asked()
    try:
        for batch in batches(plan.go, per_minute, time.sleep):
            repository_id, free = ask(ctx, batch, asked)
            if free:
                record.add([asdict(branch) for branch in free])
                moves, after = ledger.moved(len(free))
                update_refs(ctx, repository_id, [*((HEADS + b.branch, b.tip, NO_REF) for b in free), *moves])
                ledger = after
                record.add([{"deleted": [b.branch for b in free]}])
            asked.free += len(free)
    except (MeasureError, OSError) as exc:
        raise StoppedError(f"stopped after {asked.free} confirmed deletes: {exc}\nrecord: {record.path}; what became "
                           f"of its last lines: python3 scripts/dead_branches.py --restore {record.path}") from exc
    return asked


def restore(ctx: Context, wanted: Sequence[Branch], *, apply: bool, per_minute: int) -> Counter[str]:
    """Make each recorded branch again at its recorded tip. One that exists is left as it is, whatever its tip."""
    seen: Counter[str] = Counter()
    try:
        for batch in batches(wanted, per_minute, time.sleep):
            answer = repository(ctx, " ".join(
                f'r{index}:ref(qualifiedName:{json.dumps(f"refs/heads/{b.branch}")}){{target{{oid}}}}'
                for index, b in enumerate(batch)))
            tips = [(b, tip_of(answer, index, b.branch)) for index, b in enumerate(batch)]
            missing = [b for b, tip in tips if tip is None]
            if apply and missing:
                update_refs(ctx, str(part(answer, "id", "the repository")),
                            [(HEADS + b.branch, NO_REF, b.tip) for b in missing])
            seen["made again" if apply else "missing: --apply would make it again"] += len(missing)
            seen["there, at its recorded tip"] += sum(tip == b.tip for b, tip in tips)
            seen["there with another tip, left alone"] += sum(tip not in (None, b.tip) for b, tip in tips)
    except MeasureError as exc:
        raise StoppedError(f"the way back stopped after {dict(seen)}: {exc}; run it again, it skips what is "
                           "there") from exc
    return seen


def refuse_past_the_decision(plan: Plan, decision: Decision, ledger: Ledger) -> None:
    """Stop before the first delete when this run and the earlier ones under ``decision`` would pass its number."""
    total = ledger.count + len(plan.go)
    if total > decision.at_most:
        raise NoDecisionError(f"{len(plan.go)} branches would go and earlier runs deleted {ledger.count}: {total} in "
                              f"all, and {decision.address} covers at most {decision.at_most}; use --limit, or ask for "
                              "a new yes")


def show(plan: Plan, asked: Asked | None, per_minute: int, *, names: bool) -> None:
    stays = asked.stays if asked else {}
    go = [branch for branch in plan.go if branch.branch not in stays]
    kept = {**plan.stays, **stays}
    merged = sum(not branch.pulls for branch in go)
    size = min(BATCH, per_minute)
    print(f"{plan.total} branches: {len(go)} would go ({len(go) - merged} by a closed pull request, {merged} only by a "
          f"tip in the default branch), {len(kept)} stay")
    if asked:
        print(f"  of the {len(go) - merged} branches: {len(asked.merged)} with a merged pull request, "
              f"{len(go) - merged - len(asked.merged)} with none but pull requests closed without a merge")
    for why, count in Counter(kept.values()).most_common():
        print(f"  {count:5d} stay: {why}")
    print(f"a real run: about {2 * -(-len(go) // size)} GitHub calls and {-(-len(go) // per_minute)} minutes at "
          f"{per_minute} branches a minute")
    if names:
        for branch in go:
            print(f"go\t{branch.branch}\t{branch.tip}\t{','.join(f'#{n}' for n in branch.pulls) or 'merged'}")
        for name, why in sorted(kept.items()):
            print(f"stay\t{name}\t{why}")


def _at_least_one(text: str) -> int:
    if (value := int(text)) < 1:
        raise argparse.ArgumentTypeError(f"must be 1 or more, got {value}")
    return value


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    way = parser.add_mutually_exclusive_group()
    way.add_argument("--check", action="store_true", help="dry run that also asks GitHub about each branch")
    parser.add_argument("--names", action="store_true", help="dry run: print every branch, not only the counts")
    parser.add_argument("--limit", type=_at_least_one, help="only the first N branches that may go")
    parser.add_argument("--per-minute", type=_at_least_one, default=PER_MINUTE, help="branches a minute, at most")
    parser.add_argument("--restore", type=Path, metavar="RECORD", help="make the branches of a record again")
    parser.add_argument("--only", action="append", metavar="BRANCH", help="with --restore: this branch (repeatable)")
    way.add_argument("--apply", action="store_true", help="really do it; needs --decided")
    parser.add_argument("--decided", help=f"address of the comment whose first line is `{YES_LINE}`")
    args = parser.parse_args(argv)
    if args.apply and not args.decided:
        parser.error("--apply needs --decided <address of the DECIDED comment>")
    if args.only and not args.restore:
        parser.error("--only goes with --restore")
    if args.restore and (args.check or args.names or args.limit):
        parser.error("--restore takes --only, not --check, --names or --limit")
    return args


def open_context(repo_root: Path, now: datetime) -> tuple[Context, Path]:
    """The board's context for this repository, with its own cache, and the folder the records are kept in."""
    evidence, board = deploy_evidence_config.load(), board_config.load()
    folder = state_dir(board, Path.home()) / CALLER
    reader = GhReader(folder / "cache.json", now, offline=False, runner=pinned_gh(evidence.github_login),
                      refusal=cli.account_refusal(evidence, offline=False))
    return Context(repo_root=repo_root.resolve(), now=now, gh=reader, evidence=evidence, board=board), folder


def run_restore(ctx: Context, args: argparse.Namespace, decision: Decision | None) -> None:
    recorded = read_record(args.restore, None if decision is None else (ctx.repo, decision.address))
    unknown = set(args.only or ()) - {branch.branch for branch in recorded}
    if unknown:
        raise StoppedError(f"{args.restore} does not name {', '.join(sorted(unknown))}")
    wanted = [branch for branch in recorded if not args.only or branch.branch in args.only]
    for what, count in restore(ctx, wanted, apply=decision is not None, per_minute=args.per_minute).items():
        print(f"{count:5d} {what}")


def run_delete(ctx: Context, folder: Path, args: argparse.Namespace, decision: Decision | None) -> None:
    kept = github_growth_config.load(ctx.repo_root / ".hstack.yaml").kept_branches
    plan = make_plan(ctx, kept, args.limit)
    if decision is None:
        show(plan, check(ctx, plan, args.per_minute) if args.check else None, args.per_minute, names=args.names)
        print(f"nothing was deleted; this dry run made {ctx.gh.calls} GitHub calls")
        return
    ledger = read_ledger(ctx, decision)
    refuse_past_the_decision(plan, decision, ledger)
    header = {"repo": ctx.repo, "decided": decision.address, "at": ctx.now.isoformat()}
    record = Record(folder / f"{ctx.now:%Y%m%dT%H%M%SZ}.jsonl", header)
    print(f"record: {record.path}", flush=True)
    asked = delete(ctx, plan, record, ledger, args.per_minute)
    for why, count in Counter(asked.stays.values()).most_common():
        print(f"{count:5d} stayed: {why}")
    print(f"{asked.free} branches deleted; to make them again: python3 scripts/dead_branches.py --restore "
          f"{record.path}")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse(argv)
    # The bulk class stops at the higher quota floor, so this run leaves the merge gate its calls.
    os.environ.setdefault("HSTACK_GH_CLASS", "bulk")
    os.environ["HSTACK_GH_CALLER"] = CALLER
    try:
        ctx, folder = open_context(args.repo_root, datetime.now(UTC))
        decision = require_decision(ctx, args.decided) if args.apply else None
        name = f"process {os.getpid()}, started {ctx.when(ctx.now)}, {'restore' if args.restore else 'delete'}"
        with only_run(folder, f"{name} under {decision.address}") if decision else nullcontext():
            if args.restore:
                run_restore(ctx, args, decision)
            else:
                run_delete(ctx, folder, args, decision)
    except (StoppedError, NoDecisionError, MeasureError, deploy_evidence_config.EvidenceConfigError,
            board_config.BoardConfigError, ValueError, OSError) as exc:
        print(f"dead_branches: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
