"""The version check of CI: a change of the package needs a new version, any other change does not.

The step's own script runs here, in a repository made for the test, so the workflow and this file cannot drift apart.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "loseit-tests.yml"


def _script() -> str:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["version-check"]["steps"]
    (step,) = [step for step in steps if "VERSION" in step.get("env", {})]
    return step["run"]


def _git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True)


def _commit(repo: Path, *names: str) -> None:
    for name in names:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.read_text() + "more\n" if path.exists() else "first\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A clone whose version 0.1.0 is tagged at the origin, as after a merge."""
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    subprocess.run(["git", "init", "-q", "-b", "main", str(origin)], check=True)
    _commit(origin, "src/lose_it/a.py", "pyproject.toml", "README.md", "scripts/tool.sh")
    _git(origin, "tag", "v0.1.0")
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    return clone


def _check(repo: Path, version: str) -> subprocess.CompletedProcess[str]:
    env = {"VERSION": version, "PATH": "/usr/bin:/bin:/usr/local/bin"}
    return subprocess.run(
        ["bash", "-c", _script()], cwd=repo, env=env, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize(
    ("changed", "refused"),
    [
        (["scripts/tool.sh", ".hstack.yaml"], False),
        (["tests/test_a.py", "README.md"], False),
        (["src/lose_it/a.py"], True),
        (["src/lose_it/new.py"], True),
        (["pyproject.toml"], True),
    ],
)
def test_only_a_change_of_the_package_needs_a_new_version(
    repo: Path, changed: list[str], refused: bool
) -> None:
    _commit(repo, *changed)
    done = _check(repo, "0.1.0")
    assert (done.returncode != 0) is refused, done.stdout + done.stderr
    assert (changed[0] in done.stdout) is refused
    assert _check(repo, "0.1.1").returncode == 0


def test_a_tag_that_cannot_be_read_is_no_pass(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _git(tmp_path, "remote", "add", "origin", str(tmp_path / "gone"))
    assert _check(tmp_path, "0.1.0").returncode != 0
