#!/usr/bin/env python3
"""The `pr_push_record.py` command line, split out to keep each module small.

Two subcommands do the work, and the split between them is the point of the whole
mechanism: ``record-push-result`` is the WRITE, called by the push itself, and
``attribute`` is the READ, called by `pr-ownership.py`. Nothing here writes on
the read path.

``record-push-result`` no-ops (exit 0) rather than failing when the consumer
has not set ``pr_push.record_dir`` — the mechanism is opt-in, so a repo that
never configured it must still be able to use ``pr-push.sh`` as a drop-in
``git push`` replacement.

EVERY OTHER failure reaching this subcommand is likewise a WARNING (exit 0),
never a script failure: it is called by ``pr-push.sh`` only AFTER ``git
push`` has already exited zero under ``set -e``, so by construction nothing
this subcommand can raise means the push itself failed — an unidentifiable
session (`UnattributableSessionError`; neither the codex own-PR daemon nor a
bare shell sets `HSTACK_SESSION_ID` today), an unreadable config
(`ConfigUnavailableError`; `hstack` not importable in this interpreter, or a
malformed `.hstack.yaml`), a transient evidence read (`PushEvidenceError`;
e.g. a flaky `git ls-remote`), or an `OSError` writing the record file are
ALL "recording failed", never "the push failed" — a caller following
`own-pr.md` must never read exit 1 here as license to retry the push.

A repository that wants such a push to be seen sets ``pr_push.record_failure: fail``: it then ends with
:data:`NOT_RECORDED_EXIT`, a code that neither git nor a refusal of ``pr-push.sh`` uses, and says that the push
landed. ``not-recorded`` is how ``pr-push.sh`` reports a cause that only it can see.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Final

from pr_push_config import ConfigUnavailableError, configured_record_dir, record_failure_fails
from pr_push_evidence import PushEvidenceError
from pr_push_record import PushRecordError, attribute, record_push_result

#: A push that LANDED and is not recorded, where ``pr_push.record_failure`` is ``fail``.
NOT_RECORDED_EXIT: Final = 6


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PR push attribution record")
    sub = parser.add_subparsers(dest="command", required=True)
    _add_record_push_result_parser(sub)
    _add_attribute_parser(sub)
    lost = sub.add_parser("not-recorded", help="say that a push landed without its record, and end as configured")
    lost.add_argument("--reason", required=True)
    return parser


def _add_record_push_result_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    result = sub.add_parser(
        "record-push-result",
        help="record every branch a `git push --porcelain` actually updated",
    )
    result.add_argument("--repo-root", required=True)
    result.add_argument(
        "--porcelain-file", required=True, help="captured `git push --porcelain` output"
    )
    result.add_argument(
        "--refs-before-file",
        required=True,
        help=(
            "the ref snapshot taken BEFORE the push — the only immutable "
            "reading of what each source ref pointed at"
        ),
    )


def _add_attribute_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    att = sub.add_parser("attribute", help="OWN / FOREIGN / UNKNOWN for a head")
    att.add_argument(
        "--repo",
        required=True,
        help=(
            "the DESTINATION IDENTITY pr_push_evidence.repo_identity() "
            "produces, e.g. 'github.com/owner/name' or 'file:/abs/path' -- "
            "NOT a bare 'owner/name' slug, which a recorded push never has"
        ),
    )
    att.add_argument("--branch", required=True)
    att.add_argument("--head-sha", required=True)
    att.add_argument("--json", action="store_true", dest="as_json")


def _validated_repo_identity(value: str) -> str:
    """Refuse a bare `owner/name` rather than silently never matching.

    `matching_entries` compares `--repo` EXACTLY against what
    `repo_identity(url)` produced when the push was recorded -- always
    `host/full/path` (a dotted hostname) or `file:<abs path>`, never a bare
    two-segment slug. A caller that reads the OLD `owner/name` help text and
    passes e.g. `<owner>/<name>` would never match its own session's
    recorded push and read every OWN attribution as UNKNOWN forever:
    safe-direction, but silently defeats the mechanism.
    """
    text = value.strip()
    first_segment = text.split("/", 1)[0]
    if not text.startswith("file:") and "." not in first_segment:
        raise SystemExit(
            f"pr-push-record: --repo {value!r} looks like a bare 'owner/name' "
            "slug, not a destination identity. Pass the value "
            "pr_push_evidence.repo_identity() produces instead, e.g. "
            f"'github.com/{value}'."
        )
    return text


def _not_recorded(reason: str) -> int:
    if record_failure_fails():
        print(f"pr-push-record: FAILED — the push LANDED, so do not send it again, but it is not recorded: {reason}. "
              f"It will read as nobody's own (exit {NOT_RECORDED_EXIT}, `pr_push.record_failure: fail`).",
              file=sys.stderr)
        return NOT_RECORDED_EXIT
    print(f"pr-push-record: WARNING — push succeeded but not recorded: {reason}", file=sys.stderr)
    return 0


def cmd_record_push_result(args: argparse.Namespace) -> int:
    try:
        configured = configured_record_dir()
    except ConfigUnavailableError as exc:
        # `git push` (in `pr-push.sh`, ahead of this call) already
        # succeeded -- an unreadable `.hstack.yaml` must not read as a
        # failed push.
        return _not_recorded(str(exc))
    if configured is None:
        print(
            "pr-push-record: `pr_push.record_dir` is not configured in "
            ".hstack.yaml, so this consumer has not opted into push "
            "attribution -- nothing recorded (the push itself already "
            "happened; this is not a failure)."
        )
        return 0
    try:
        entries = record_push_result(
            porcelain=Path(args.porcelain_file).read_text(encoding="utf-8"),
            refs_before=Path(args.refs_before_file).read_text(encoding="utf-8"),
            repo_root=Path(args.repo_root),
        )
    except (PushRecordError, PushEvidenceError, ConfigUnavailableError, OSError) as exc:
        # `record-push-result` is called ONLY after `git push` (in
        # `pr-push.sh`, under `set -e`) has already exited zero -- a
        # transient `git ls-remote` failure, an unexpected porcelain shape,
        # or an OSError writing the record dir are all "recording failed",
        # never "the push failed". One answer for every one of them, not
        # just the two named subclasses: a caller that follows
        # `own-pr.md` must never read exit 1 here as "retry the push"
        # (the header comment already promised this
        # for ALL failures, not only `UnattributableSessionError` and
        # `ConfigUnavailableError`).
        return _not_recorded(str(exc))
    return _report_recorded(entries)


def _report_recorded(entries: list[dict[str, object]]) -> int:
    if not entries:
        print(
            "pr-push-record: this push provably moved no branch (already up "
            "to date, a deletion, a rejection, a dry run, or a destination "
            "that does not hold what this push sent), so nothing was "
            "recorded — which is correct: a ref this session did not move is "
            "not this session's push."
        )
        return 0
    for entry in entries:
        print(
            f"pr-push-record: recorded {entry['repo']}@{entry['branch']} at "
            f"{entry['sha']} as {entry['session_id']}"
            + (f", Claude session {entry['claude_session']}" if "claude_session" in entry else "")
        )
    return 0


def cmd_attribute(args: argparse.Namespace) -> int:
    repo = _validated_repo_identity(args.repo)
    verdict = attribute(repo=repo, branch=args.branch, head_sha=args.head_sha)
    if args.as_json:
        print(
            json.dumps(
                {
                    "state": verdict.state,
                    "reason": verdict.reason,
                    "session_id": verdict.session_id,
                    "recorded_at": verdict.recorded_at,
                    "clock_measures_foreign_activity": (
                        verdict.clock_measures_foreign_activity
                    ),
                }
            )
        )
    else:
        print(f"pr-push-record: {verdict.state} — {verdict.reason}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "record-push-result":
        return cmd_record_push_result(args)
    if args.command == "attribute":
        return cmd_attribute(args)
    if args.command == "not-recorded":
        return _not_recorded(args.reason)
    raise PushRecordError(
        f"unhandled subcommand {args.command!r}. Every parser branch dispatches "
        "explicitly — a silent fallthrough here would exit 0 having recorded "
        "nothing."
    )


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
