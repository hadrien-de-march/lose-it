#!/usr/bin/env python3
"""Record a pre-merge check's refusal, and let the pre-push hook read it back (hstack#6181).

``guarded-gh-pr-merge.sh`` runs each consumer pre-merge check at the merge
boundary. Before this module the refusal lived only on stderr, so the pre-push
hook's ``medium_only_defer`` rule could not tell that a named check, not a
conflict or red CI, was what stopped the merge, and it refused the one-line push
that clears the check (QTP #24819, check ``seed-rows-valid``).

Two subcommands:

* ``record``: called by the merge gate when a check refuses. Revokes the same head's
  earlier record first, whatever the new diagnostic says, then stores the check's
  name, its refusal line, the head it refused, and the paths of THAT head's tree its
  report names (never the recording checkout's index: it may sit on the base), in
  ``<git-common-dir>/hstack-premerge-refusals/pr-<N>.json``.
* ``clear``: called by the merge gate when the checks pass on the same head; it deletes that head's record.
* ``check``: called by the pre-push hook. Exit 0 only when the recorded refusal
  is on the head being pushed over AND the pushed diff touches only paths the
  check named; the allowance is appended to ``exceptions.jsonl`` beside the
  record. Every other case exits 1 with the reason (fail closed).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

_REFUSED = re.compile(r"REFUSED: pre-merge check (\S+) exited (\d+)")
_STRIP = "\"'`()[]{}<>,;:"


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed (rc={proc.returncode}): {proc.stderr.strip()}")
    return proc.stdout


def _store(repo: Path) -> Path:
    common = Path(_git(repo, "rev-parse", "--git-common-dir").strip())
    if not common.is_absolute():
        common = repo / common
    return common / "hstack-premerge-refusals"


def _fetch_if_missing(repo: Path, head: str) -> None:
    """Fetch ``head`` from ``origin`` when git says this clone lacks it; any other failed read raises git's words."""
    target = f"{head}^{{commit}}"
    probe = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch-check=%(objecttype)"], input=f"{target}\n",
                           capture_output=True, text=True, check=False)
    if probe.returncode != 0:
        raise RuntimeError(f"git cat-file of {head} failed (rc={probe.returncode}): {probe.stderr.strip()}")
    answer = probe.stdout.strip()
    if answer == f"{target} missing":
        _git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", head)
    elif answer != "commit":
        raise RuntimeError(f"git cat-file of {head} answered {answer!r}, not a commit: {probe.stderr.strip()}")


def head_paths(repo: Path, head: str) -> set[str]:
    """Every path in the tree of ``head``, the reviewed commit, fetched from ``origin`` when this clone lacks it."""
    _fetch_if_missing(repo, head)
    return {path for path in _git(repo, "ls-tree", "-r", "-z", "--name-only", head).split("\0") if path}


def named_paths(report: str, tracked: set[str]) -> list[str]:
    """Tracked files a check report names, as bare paths (a ``:line`` suffix is dropped)."""
    found: set[str] = set()
    for raw in report.split():
        token = raw.strip(_STRIP)
        candidates = {token, re.sub(r":\d+(:\d+)?$", "", token), token.rstrip(".")}
        found.update(c for c in candidates if c in tracked)
    return sorted(found)


def parse_refusal(report: str) -> tuple[str, str, int, str] | None:
    """The refused check's name, refusal line, exit code and ITS OWN report, or None when no check refused.

    The diagnostic holds every check that ran, so the report is cut at the refusing check's start banner
    (``pre-merge check: <name> for PR #``): a path named by an earlier, passing check never authorizes a push.
    """
    lines = [line.strip() for line in report.splitlines() if line.strip()]
    refusals = [(i, m) for i, line in enumerate(lines) if (m := _REFUSED.search(line))]
    if not refusals:
        return None
    index, match = refusals[-1]
    name = match.group(1)
    banner = f"pre-merge check: {name} for PR #"
    start = max((i for i in range(index) if lines[i].startswith(banner)), default=None)
    if start is None:
        return None
    body = lines[start + 1 : index]
    # A check that ends without a newline leaves the wrapper's marker on its last line.
    glued = lines[index][: match.start()].strip()
    if glued:
        body.append(glued)
    return name, (body[-1] if body else lines[index]), int(match.group(2)), "\n".join(body)


def cmd_record(args: argparse.Namespace) -> int:
    # The newest attempt on a head supersedes its earlier refusal even when it names no check (hstack#6890): a stale
    # record would keep allowing a push. A failed revocation says so itself; a refusal parsed below replaces the file.
    revoked = cmd_clear(args) == 0
    repo = Path(args.repo_root)
    report = Path(args.diag_file).read_text(encoding="utf-8", errors="replace")
    parsed = parse_refusal(report)
    if parsed is None:
        kept = "" if revoked else " and the earlier record could NOT be revoked"
        sys.stderr.write("pre_merge_refusal: no 'REFUSED: pre-merge check' line in the diagnostic; nothing recorded"
                         f"{kept}\n")
        return 1
    name, line, rc, check_report = parsed
    record = {
        "pr": args.pr,
        "head": args.head,
        "check": name,
        "exit_code": rc,
        "refusal_line": line,
        "paths": named_paths(check_report, head_paths(repo, args.head)),
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    store = _store(repo)
    store.mkdir(parents=True, exist_ok=True)
    target = store / f"pr-{args.pr}.json"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    tmp.replace(target)
    return 0


def cmd_clear(args: argparse.Namespace) -> int:
    """A passing pre-merge run on the same head revokes its recorded refusal."""
    path = _store(Path(args.repo_root)) / f"pr-{args.pr}.json"
    try:
        if path.is_file() and json.loads(path.read_text(encoding="utf-8")).get("head") == args.head:
            path.unlink()
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"pre_merge_refusal: could not clear {path}: {exc}\n")
        return 1
    return 0


class Denied(Exception):
    """The pushed diff is not covered by a recorded refusal; the message is the reason."""


def _covering_record(repo: Path, args: argparse.Namespace) -> tuple[Path, dict[str, object], list[str]]:
    """The recorded refusal, and the pushed files, when the record is on the reviewed head and names a path."""
    store = _store(repo)
    path = store / f"pr-{args.pr}.json"
    if not path.is_file():
        raise Denied(f"no pre-merge refusal is recorded for PR #{args.pr} ({path})")
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("head") != args.old:
        raise Denied(f"the recorded refusal is on head {record.get('head')}, not the reviewed head {args.old}")
    if not record.get("paths"):
        raise Denied(f"check {record.get('check')} refused but its report names no tracked path")
    changed = [p for p in _git(repo, "diff", "--no-renames", "--name-only", "-z", args.old, args.new).split("\0") if p]
    return store, record, changed


def _log_allowed(store: Path, record: dict[str, object], changed: list[str], pr: str) -> None:
    entry = {
        "pr": pr,
        "check": record["check"],
        "refusal_line": record["refusal_line"],
        "pushed": changed,
        "at": datetime.now(UTC).isoformat(),
    }
    with (store / "exceptions.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry) + "\n")


def cmd_check(args: argparse.Namespace) -> int:
    try:
        store, record, changed = _covering_record(Path(args.repo_root), args)
        named = {str(p) for p in record["paths"]}  # type: ignore[attr-defined]
        outside = [p for p in changed if p not in named]
        if not changed:
            raise Denied("the push changes no file")
        if outside:
            raise Denied(
                f"the push touches {', '.join(outside)}, which check {record['check']} did not name "
                f"(it named: {', '.join(sorted(named))})"
            )
    except Denied as why:
        sys.stderr.write(f"pre_merge_refusal: not allowed - {why}\n")
        return 1
    except (RuntimeError, ValueError, OSError) as exc:
        sys.stderr.write(f"pre_merge_refusal: not allowed - cannot read the refusal or the pushed diff: {exc}\n")
        return 1
    _log_allowed(store, record, changed, args.pr)
    line = record["refusal_line"]
    sys.stdout.write(f"check {record['check']} refused the merge ({line}); push touches only {', '.join(changed)}\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--repo-root", required=True)
    rec.add_argument("--pr", required=True)
    rec.add_argument("--head", required=True)
    rec.add_argument("--diag-file", required=True)
    rec.set_defaults(func=cmd_record)
    clr = sub.add_parser("clear")
    clr.add_argument("--repo-root", required=True)
    clr.add_argument("--pr", required=True)
    clr.add_argument("--head", required=True)
    clr.set_defaults(func=cmd_clear)
    chk = sub.add_parser("check")
    chk.add_argument("--repo-root", required=True)
    chk.add_argument("--pr", required=True)
    chk.add_argument("--old", required=True)
    chk.add_argument("--new", required=True)
    chk.set_defaults(func=cmd_check)
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except RuntimeError as exc:  # a git read failed: nothing is recorded, cleared or allowed on a guess
        sys.stderr.write(f"pre_merge_refusal: {args.cmd} for {args.pr} failed, nothing was written: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
