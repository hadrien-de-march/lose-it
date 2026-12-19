"""The inherited-failure ratchet the static preflight applies to a failed full-tree size check.

Split out of ``pr_push_static_preflight.py`` (hstack#4367, #4368) to keep that file under the 400-line
cap. It holds no policy of its own: it re-runs the failed check for a JSON report and hands that report
to ``scripts/ratchet_inherited_failures.py``, the same classifier CI uses.
"""

from __future__ import annotations

import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

BASE_COMMAND = "{py} scripts/check_function_size_cap.py --full-tree --enforce --base {{base_sha}} --head {{base_sha}} --repo-root {{repo_root}} --json {{json}}"


def base_ref_of(check_argv: list[str]) -> str:
    """The base ref the check measures against (its `--base` value): the PR's own base on a stacked PR."""
    return check_argv[check_argv.index("--base") + 1] if "--base" in check_argv else "origin/main"


def _resolve_base(repo_root: Path, base_ref: str) -> tuple[str, str]:
    runs = [subprocess.run(["git", "-C", str(repo_root), "rev-parse", *a], capture_output=True, text=True, check=False)
            for a in ([base_ref], ["--path-format=absolute", "--git-common-dir"])]
    (base, common), failed = [r.stdout.strip() for r in runs], [r.stderr.strip() for r in runs if r.returncode]
    if failed:
        raise RuntimeError(f"cannot resolve {base_ref} or the git common dir in {repo_root}: {'; '.join(failed)}")
    return base, common


def _ratchet_argv(repo_root: Path, check_argv: list[str], base: str, common: str, head_json: Path) -> list[str]:
    rerun = subprocess.run([*check_argv, "--json", str(head_json)], cwd=str(repo_root), capture_output=True, text=True, check=False)
    if rerun.returncode != 1:
        raise RuntimeError(f"the full-tree check exited 1, then {rerun.returncode} when re-run for its report: {rerun.stderr.strip() or rerun.stdout.strip()}")
    prints = sorted(str(f.relative_to(repo_root)) for f in (repo_root / "scripts").glob("*function_size_cap*.py"))
    return [sys.executable, "scripts/ratchet_inherited_failures.py", "--check", "code-size-full-tree",
            "--format", "size-gate", "--head", str(head_json), "--base-sha", base, "--repo-root", ".",
            "--record-dir", str(Path(common) / "hstack-ratchet-base-records"),
            "--base-command", BASE_COMMAND.format(py=shlex.quote(sys.executable)), "--fingerprint-file", *prints]


def run_ratchet(repo_root: Path, check_argv: list[str]) -> subprocess.CompletedProcess[str]:
    """Run the ratchet for a failed full-tree check; RuntimeError names what could not be prepared.

    The report directory lives only until the ratchet subprocess has finished.
    """
    base, common = _resolve_base(repo_root, base_ref_of(check_argv))
    with tempfile.TemporaryDirectory(prefix="preflight-size-") as scratch:
        argv = _ratchet_argv(repo_root, check_argv, base, common, Path(scratch) / "head.json")
        return subprocess.run(argv, cwd=str(repo_root), capture_output=True, text=True, check=False)
