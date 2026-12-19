#!/usr/bin/env python3
"""Save, and later prove, a ratchet's result on a base commit (hstack#4311).

``ratchet_inherited_failures.py`` needs the ratchet's findings on the PR's BASE to tell an inherited failure
from an introduced one. Re-running the ratchet on the base costs a full pass on every red head (lose-it
measured 60-77 s). Every PR base is a ``main`` commit, so the result is a pure function of that commit and
is worth keeping once per commit.

WHERE THE RECORD LIVES
======================
In a directory on the runner (``--record-dir``; the rendered step passes ``$RUNNER_TOOL_CACHE``, which a
self-hosted runner keeps between jobs). The first red head on a base runs the check on that base and
saves the result; the next red head on the same base reads it. hstack has no per-main-commit workflow to
produce records ahead of time (a harvest-on-merge workflow would write the same file through the ``record``
subcommand below), and a commit status or artifact would need that workflow or a write token the PR job does
not hold. A record is therefore a memo of a run THIS machinery made, never a claim a PR can plant.

WHEN A RECORD IS TRUSTED
========================
Only when it is provably the run the PR job would do: the SAME check name, the SAME base commit, the SAME
key (the sha256 of the base command plus the bytes of every ``--fingerprint-file``, so a PR that edits the
checker reads no record), and a COMPLETED run (exit 0 or 1). Anything else, a missing, unreadable, mismatched
or incomplete record, is said on stdout and the check is RE-RUN live on the base. A record is never read as a
pass, and a live base run that did not complete raises :class:`RecordError`.

The base command is split with ``shlex`` (no shell). ``{base_sha}``, ``{repo_root}`` and ``{json}`` in it
are replaced; ``{json}`` is where the command must write its report.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

#: Bumped whenever the record's meaning changes; part of the key too.
SCHEMA = 1
#: Records kept per directory; the oldest are pruned after a save.
KEEP_RECORDS = 64
#: Exit codes of a COMPLETED check run: clean, or findings reported.
COMPLETED = (0, 1)


class RecordError(RuntimeError):
    """The record cannot be produced or used; the message names why."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def record_key(check: str, base_command: str, fingerprint_files: list[Path]) -> str:
    """The digest a record is valid for: the check, the command and the checker's own bytes."""
    parts = [f"s{SCHEMA}", check, base_command]
    for path in sorted(fingerprint_files):
        try:
            parts.append(f"{path.name}={_sha256(path.read_bytes())}")
        except OSError as exc:
            raise RecordError(f"cannot hash the checker file {path} for the record key: {exc}") from exc
    return _sha256("\n".join(parts).encode())


def record_path(record_dir: Path, check: str, sha: str, key: str) -> Path:
    """One file per (check, base commit, key)."""
    return record_dir / f"ratchet-{check}-{sha}-{key[:16]}.json"


def load_report(path: Path, check: str, sha: str, key: str) -> tuple[str, int]:
    """The recorded report text and rc, or raise :class:`RecordError` naming why it is not usable."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RecordError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RecordError(f"{path} is not a JSON object")
    for field, want in (("schema", SCHEMA), ("check", check), ("sha", sha), ("key", key)):
        if data.get(field) != want:
            raise RecordError(f"{path} has {field} {data.get(field)!r}, not {want!r}")
    rc, report = data.get("rc"), data.get("report")
    if isinstance(rc, bool) or rc not in COMPLETED:
        raise RecordError(f"{path} holds rc {rc!r}, not a completed run {COMPLETED}")
    if not isinstance(report, str) or not report.strip():
        raise RecordError(f"{path} holds no report")
    return report, int(rc)


def save_report(path: Path, check: str, sha: str, key: str, rc: int, report: str) -> None:
    """Write the record atomically (temp file, then rename) and prune the directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": SCHEMA, "check": check, "sha": sha, "key": key, "rc": rc, "report": report}
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".record-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(tmp_name, path)
    stale = sorted(path.parent.glob("ratchet-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[KEEP_RECORDS:]
    for old in stale:
        old.unlink(missing_ok=True)


def run_live(base_command: str, base_sha: str, repo_root: Path, scratch: Path) -> tuple[Path, int]:
    """Run the check on the base; return its report path and rc, or raise if the run did not complete."""
    report = scratch / "base-report"
    substitutions = {"{base_sha}": base_sha, "{repo_root}": str(repo_root), "{json}": str(report)}
    argv = shlex.split(base_command)
    for placeholder, value in substitutions.items():
        argv = [part.replace(placeholder, value) for part in argv]
    # Captured: the base's own ::error:: lines would annotate this PR with findings it did not write.
    proc = subprocess.run(argv, cwd=repo_root, check=False, capture_output=True, text=True)
    if proc.returncode not in COMPLETED:
        tail = (proc.stdout + proc.stderr).strip()[-800:]
        raise RecordError(
            f"the check on the base {base_sha} exited {proc.returncode} (not a completed run {COMPLETED}): {tail}"
        )
    if not report.is_file():
        raise RecordError(f"the check on the base {base_sha} exited {proc.returncode} but wrote no report at {report}")
    return report, proc.returncode


def resolve(record_dir: Path, check: str, sha: str, key: str, base_command: str, repo_root: Path) -> tuple[Path, str]:
    """The base's report file and a phrase naming where it came from: the record, else a live run."""
    path = record_path(record_dir, check, sha, key)
    scratch = Path(tempfile.mkdtemp(prefix="ratchet-base-"))
    try:
        report, rc = load_report(path, check, sha, key)
        out = scratch / "base-report"
        out.write_text(report, encoding="utf-8")
        return out, f"the saved record {path} (rc={rc})"
    except RecordError as exc:
        print(f"::notice::no usable saved record of {check} for the base {sha} ({exc}); "
              "running the check on the base now.")
    out, rc = run_live(base_command, sha, repo_root, scratch)
    try:
        save_report(path, check, sha, key, rc, out.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"::warning::could not save the record {path} ({exc}); the next head on this base re-runs the check.")
    return out, f"a live run of the check on the base (rc={rc})"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record", help="run the check on a base commit and save the record (for a harvest workflow)")
    rec.add_argument("--check", required=True)
    rec.add_argument("--sha", required=True)
    rec.add_argument("--repo-root", type=Path, required=True)
    rec.add_argument("--record-dir", type=Path, required=True)
    rec.add_argument("--base-command", required=True)
    rec.add_argument("--fingerprint-file", type=Path, nargs="+", action="extend", default=[])
    return parser


def main(argv: list[str] | None = None) -> int:
    """``record``: always run live and save; exit 0 saved, 2 not saved."""
    args = _parser().parse_args(argv)
    try:
        key = record_key(args.check, args.base_command, args.fingerprint_file)
        scratch = Path(tempfile.mkdtemp(prefix="ratchet-base-"))
        out, rc = run_live(args.base_command, args.sha, args.repo_root, scratch)
        path = record_path(args.record_dir, args.check, args.sha, key)
        save_report(path, args.check, args.sha, key, rc, out.read_text(encoding="utf-8"))
    except (RecordError, OSError) as exc:
        print(f"ratchet base record: {exc}", file=sys.stderr)
        return 2
    print(f"recorded {args.check} for {args.sha}: rc={rc} -> {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
