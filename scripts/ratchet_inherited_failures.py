#!/usr/bin/env python3
"""Tell a ratchet failure a PR INHERITED from its base from one the PR INTRODUCED (hstack#4311).

A cheap ratchet in the ``quality`` job can fail on a head for a defect the PR did not write: the base
already carries it (a full-tree size gate on a tree whose base holds an over-cap function, for example).
The red row then blocks a merge and sends the owner into work that is not theirs. This script runs after
the ratchet failed on the head and decides, finding by finding.

The rule, exactly: every head finding must appear on the base IDENTICALLY, same check, same finding id AND
same message. The message carries the measured value, so a head that grows an already-over-cap function
still differs and still FAILS. Anything not provably inherited fails: an unreadable report, a head report
with no finding although the check failed, a base run that did not complete.

The base's findings come from ``ratchet_base_record.py``: a saved record of that exact base commit when one
proves out, otherwise a live run of the same check on the base. A missing or unreadable record is said out
loud and never read as a pass.

Policy knob ``ci.ratchet_inherited`` of ``.hstack.yaml``, read from the BASE revision so a PR cannot
relax its own gate: ``warn`` (default) reports inherited findings as a warning and fails on introduced
ones; ``fail`` fails on every finding, as before this script existed.

Report formats (``--format``):

* ``size-gate``: the ``--json`` report of ``check_function_size_cap.py --full-tree``;
* ``findings``: ``{"findings": [{"id": "...", "message": "..."}]}``, for any other ratchet;
* ``junit``: a JUnit XML report, one finding per failed or errored test case.

Exit codes: 0 every failure inherited (or the knob is ``warn`` and nothing is introduced), 1 at least one
finding introduced (or the knob is ``fail``), 2 not provable (usage, unreadable report or knob, base run
incomplete).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ratchet_base_record as base_record  # noqa: E402 — sys.path bootstrap must precede the import
from ratchet_base_record import RecordError  # noqa: E402 — same bootstrap

#: One finding: its id and the message that names what is wrong.
Failure = tuple[str, str]

CONFIG_PATH = ".hstack.yaml"
MODES = ("warn", "fail")
DEFAULT_MODE = "warn"
FORMATS = ("size-gate", "findings", "junit")
#: Failures printed per category; the count is always complete.
LIST_LIMIT = 50


class ReportError(RuntimeError):
    """A report could not be read; the message names the file."""


def _read_json(report: Path) -> object:
    try:
        return json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReportError(f"cannot read JSON report {report}: {exc}") from exc


def _size_gate(report: Path) -> set[Failure]:
    data = _read_json(report)
    rows = data.get("violations") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ReportError(f"{report} has no 'violations' list; it is not a size-gate report")
    found: set[Failure] = set()
    for row in rows:
        try:
            ident = f"size:{row['kind']}:{row['path']}:{row['symbol']}"
            found.add((ident, f"{row['lines']} lines (cap {row['cap']})"))
        except (KeyError, TypeError) as exc:
            raise ReportError(f"{report}: violation row {row!r} lacks {exc}") from exc
    return found


def _findings(report: Path) -> set[Failure]:
    data = _read_json(report)
    rows = data.get("findings") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ReportError(f"{report} has no 'findings' list")
    try:
        return {(str(row["id"]), str(row.get("message", "")).strip()) for row in rows}
    except (KeyError, AttributeError, TypeError) as exc:
        raise ReportError(f"{report}: a finding lacks an 'id' ({exc!r})") from exc


def _junit(report: Path) -> set[Failure]:
    try:
        root = ET.parse(report).getroot()
    except (OSError, ET.ParseError) as exc:
        raise ReportError(f"cannot read JUnit report {report}: {exc}") from exc
    found: set[Failure] = set()
    for case in root.iter("testcase"):
        test_id = f"{case.get('classname', '')}::{case.get('name', '')}"
        for tag in ("failure", "error"):
            for node in case.findall(tag):
                # The diagnostic is the message attribute, else the element's text: a report that carries the
                # measured value only as text must still tell 40 from 50 (review round 2).
                found.add((f"{tag}:{test_id}", (node.get("message") or node.text or "").strip()))
    return found


_LOADERS: dict[str, Callable[[Path], set[Failure]]] = {"size-gate": _size_gate, "findings": _findings, "junit": _junit}


def failures(report: Path, fmt: str) -> set[Failure]:
    """Every finding of ``report`` as ``(id, message)``; ``fmt`` is one of :data:`FORMATS`."""
    return _LOADERS[fmt](report)


def introduced(head: set[Failure], base: set[Failure]) -> set[Failure]:
    """The head findings the base does not show IDENTICALLY."""
    return head - base


def _git(repo_root: Path, *args: str) -> str:
    """``git -C repo_root args``; a failure raises :class:`ReportError` carrying git's own diagnostic."""
    done = subprocess.run(["git", "-C", str(repo_root), *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise ReportError(f"git {' '.join(args)} failed in {repo_root} (exit {done.returncode}): {done.stderr.strip()}")
    return done.stdout


def _ci_block(config_text: str, source: str) -> dict[object, object]:
    """The ``ci`` mapping of a ``.hstack.yaml``, validated like ``hstack.ci_ratchet_knobs`` (empty when absent)."""
    try:
        doc = yaml.safe_load(config_text) or {}
    except yaml.YAMLError as exc:
        raise ReportError(f"{source} does not parse: {exc}") from exc
    if not isinstance(doc, dict):
        raise ReportError(f"{source} is not a mapping at the top level")
    if "ci" not in doc:
        return {}
    block = doc["ci"]
    if not isinstance(block, dict):
        raise ReportError(f"{source}: `ci` must be a mapping when the key is present; got {block!r}")
    unknown = sorted(str(key) for key in block if key != "ratchet_inherited")
    if unknown:
        raise ReportError(f"{source}: `ci` has unknown keys: {', '.join(unknown)}. Allowed keys are ratchet_inherited.")
    return block


def read_mode(repo_root: Path, revision: str) -> str:
    """``ci.ratchet_inherited`` as ``revision`` declares it; a file confirmed absent there means :data:`DEFAULT_MODE`.

    Any git failure (bad revision, not a repository, permissions) and any malformed ``ci`` block raise
    :class:`ReportError`: only a confirmed absence, or an absent key, selects the default.
    """
    source = f"{CONFIG_PATH} at {revision[:12]}"
    if not _git(repo_root, "ls-tree", "--name-only", revision, "--", CONFIG_PATH).strip():
        print(f"::notice::{source}: file absent, so ci.ratchet_inherited takes {DEFAULT_MODE}.")
        return DEFAULT_MODE
    block = _ci_block(_git(repo_root, "show", f"{revision}:{CONFIG_PATH}"), source)
    mode = block.get("ratchet_inherited", DEFAULT_MODE)
    if mode not in MODES:
        raise ReportError(f"{source}: ci.ratchet_inherited must be one of {MODES}; got {mode!r}")
    return str(mode)


def _print_list(label: str, rows: set[Failure]) -> None:
    ordered = sorted(rows)
    for ident, message in ordered[:LIST_LIMIT]:
        print(f"  {label}: {ident}: {message[:300]}")
    if len(ordered) > LIST_LIMIT:
        print(f"  ... and {len(ordered) - LIST_LIMIT} more {label} finding(s)")


def verdict(check: str, head: set[Failure], base: set[Failure], base_sha: str, source: str) -> int:
    """Print the classification and return the exit code: 0 all inherited, 1 something introduced."""
    new = introduced(head, base)
    old = head - new
    if new:
        print(f"::error::{check}: {len(new)} finding(s) are NOT on the base {base_sha} identically, "
              "so THIS PR introduced them.")
        _print_list("introduced", new)
        if old:
            print(f"{check}: {len(old)} further finding(s) are inherited from the base ({source}) and do not fail:")
            _print_list("inherited", old)
        return 1
    print(
        f"::warning title={check}: failures inherited from the base, not this PR::all {len(head)} finding(s) occur "
        f"identically on the base {base_sha} ({source}). The ::error:: lines of the check above are those inherited "
        "findings. Fix them at the source on the base branch."
    )
    _print_list("inherited", old)
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--check", required=True, help="the ratchet's name; part of the record key")
    parser.add_argument("--format", choices=FORMATS, required=True, dest="fmt")
    parser.add_argument("--head", type=Path, required=True, help="the report the failed head run wrote")
    parser.add_argument("--base-sha", required=True, help="the base commit; named in the verdict")
    parser.add_argument("--repo-root", type=Path, required=True, help="a checkout holding the base commit")
    parser.add_argument("--mode", choices=("auto", *MODES), default="auto", help="auto reads ci.ratchet_inherited")
    parser.add_argument("--record-dir", type=Path, required=True, help="where main's saved base records live")
    parser.add_argument("--base-command", required=True, help="the live base run; {base_sha} {repo_root} {json}")
    parser.add_argument("--fingerprint-file", type=Path, nargs="+", action="extend", default=[],
                        help="a checker file hashed into the key")
    return parser


def run(args: argparse.Namespace) -> int:
    """Classify the head failures of ``args`` against the base; see the module docstring."""
    mode = read_mode(args.repo_root, args.base_sha) if args.mode == "auto" else args.mode
    if mode == "fail":
        print(f"::error::{args.check} failed; ci.ratchet_inherited is 'fail' at the base, "
              "so no failure is read as inherited.")
        return 1
    head = failures(args.head, args.fmt)
    if not head:
        print(f"::error::{args.check}: the head report {args.head} lists NO finding although the check failed; "
              "that is not a verdict on findings (internal error) and cannot be inherited.")
        return 2
    key = base_record.record_key(args.check, args.base_command, args.fingerprint_file)
    base_json, source = base_record.resolve(
        args.record_dir, args.check, args.base_sha, key, args.base_command, args.repo_root
    )
    return verdict(args.check, head, failures(base_json, args.fmt), args.base_sha, source)


def main(argv: list[str] | None = None) -> int:
    """Entry point; every unprovable case exits 2 with a message naming its cause."""
    args = _parser().parse_args(argv)
    try:
        return run(args)
    except (ReportError, RecordError) as exc:
        print(f"::error::{args.check}: {exc} — cannot prove the failures are inherited; failing closed.")
        return 2


if __name__ == "__main__":
    sys.exit(main())
