"""The evidence rebuilt with each version main had of the reviewer's instructions and of the extractor.

A session runs the extractor of its own worktree, which may be some days older or newer than the audit's checkout. A
difference between two versions of our own code is not tampering, so a difference counts only once every recent version
of main shows it. An older version that cannot be read, or that does not start, therefore ends the comparison without
a result: only a version that read the log and refused it says that it did not write the evidence.
"""

from __future__ import annotations

import ast
import base64
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

import session_review_extract
from session_review_audit_answers import facts, without_answer
from session_review_audit_logs import ReviewerLog
from session_review_brief import sha256_text
from session_review_extract import AGENT_TYPE, RunFacts, SecretFound
from session_review_github import Api, ApiError, json_list
from session_review_records import PREFIX

AGENT_PATH = f".claude/agents/{AGENT_TYPE}.md"
VERSIONS_READ = 8
SECONDS = 120
REFUSED = 3
#: Run in one version's folder. The extractor refuses a log with these two errors; any other end is a broken version.
_RUN = f"""
import json, sys
sys.path.insert(0, sys.argv[1])
import session_review_extract as e
given = json.load(sys.stdin)
run, log = e.RunFacts(**given["run"]), given["log"].encode("utf-8", "surrogateescape")
try:
    print(json.dumps(e.extract(log, given["meta"], run, given["agent_file"])))
except (RuntimeError, ValueError):
    sys.exit({REFUSED})
"""


class VersionsUnreadable(RuntimeError):
    """An older version of our own code could not be read or run, so a difference proves nothing yet."""


def main_text(api: Api, repo: str, path: str, ref: str = "main") -> str:
    """A file of the default branch as GitHub has it: the local checkout may be behind."""
    answer = api("GET", f"repos/{repo}/contents/{path}?ref={ref}", None)
    if not isinstance(answer, Mapping) or answer.get("encoding") != "base64":
        raise ApiError(f"GET {path} at {ref} answered no file")
    return base64.b64decode(str(answer.get("content"))).decode("utf-8")


def live_tags(api: Api, repo: str) -> dict[str, str]:
    """Every evidence tag there is: run id to the tag's own object, which changes when the tag is made again. GitHub
    gives this list whole and has no pages of it: each further page would be the same list again."""
    path = f"repos/{repo}/git/matching-refs/tags/{PREFIX}/"
    found = {}
    for item in json_list(api("GET", path, None), path):
        target = item.get("object")
        name = str(item.get("ref")).rpartition("/")[2]
        if name.isdecimal() and isinstance(target, Mapping):
            found[name] = str(target.get("sha"))
    return found


def _ran(argv: list[str], given: str | None = None, more: Mapping[str, str] | None = None
         ) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, input=given, capture_output=True, text=True, encoding="utf-8", check=False,
                              timeout=SECONDS, env={**os.environ, **(more or {})})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise VersionsUnreadable(f"{argv[0]} did not run: {error}") from error


def _command(argv: list[str], more: Mapping[str, str] | None = None) -> str:
    done = _ran(argv, more=more)
    if done.returncode:
        raise VersionsUnreadable(f"{' '.join(argv[:4])} exited {done.returncode}: {done.stderr.strip()[-300:]}")
    return done.stdout


def _imported(text: str) -> Iterator[str]:
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            yield node.module


def _needed(names: Collection[str], read: Callable[[str], str]) -> dict[str, str]:
    """The extractor and every module of its folder that it imports, itself or through another one: name to text."""
    found: dict[str, str] = {}
    wanted = [f"{session_review_extract.__name__}.py"]
    while wanted:
        name = wanted.pop()
        if name in names and name not in found:
            found[name] = read(name)
            wanted += [f"{module.partition('.')[0]}.py" for module in _imported(found[name])]
    return found


class Git(Protocol):
    """git on one checkout: its words in, what it printed out."""

    def __call__(self, *words: str) -> str: ...


def _git(modules: Path, scratch: Path) -> Git:
    """git on the checkout, with every object it fetches kept in *scratch*: a dry run must leave the checkout as it is,
    and a pass has no business in it either."""
    git, own = ["git", "-C", str(modules)], scratch / "objects"
    own.mkdir()
    there = _command([*git, "rev-parse", "--path-format=absolute", "--git-path", "objects"]).strip()
    objects = {"GIT_OBJECT_DIRECTORY": str(own), "GIT_ALTERNATE_OBJECT_DIRECTORIES": there}
    return lambda *words: _command([*git, *words], objects)


def _written(git: Git, commit: str, scratch: Path) -> Path:
    """One version of the extractor and what it imports, as files."""
    folder = scratch / commit
    folder.mkdir()
    names = {Path(name).name for name in git("ls-tree", "--name-only", commit, "./").split()}
    for name, text in _needed(names, lambda name: git("show", f"{commit}:./{name}")).items():
        (folder / name).write_text(text, encoding="utf-8")
    return folder


def main_versions(modules: Path, scratch: Path) -> list[Path]:
    """The extractor of main's last changes to it, newest first, each in a folder under *scratch*. The commit comes
    from the server, and no reference of the checkout moves."""
    git = _git(modules, scratch)
    newest = git("ls-remote", "--exit-code", "origin", "refs/heads/main").split()[0]
    git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--no-auto-maintenance", "--refmap=",
        "origin", "main")
    files = sorted(_needed({path.name for path in modules.glob("*.py")},
                           lambda name: (modules / name).read_text(encoding="utf-8")))
    commits = git("log", f"-{VERSIONS_READ}", "--format=%H", newest, "--", *files).split()
    return [_written(git, commit, scratch) for commit in commits]


def _by_version(folder: Path, given: str) -> Mapping[str, object] | None:
    """The evidence by one older version; ``None`` when that version refuses the log, so it did not write it."""
    done = _ran([sys.executable, "-I", "-c", _RUN, str(folder)], given)
    if done.returncode == REFUSED:
        return None
    if done.returncode:
        why = (done.stderr.strip().splitlines() or ["no word"])[-1][:200]
        raise VersionsUnreadable(f"the extractor of main at {folder.name[:12]} exited {done.returncode}: {why}")
    return {str(key): value for key, value in json.loads(done.stdout).items()}


def built(content: bytes, meta: Mapping[str, object], run: RunFacts, agent_file: str) -> Mapping[str, object]:
    """The evidence of a log. A submission refuses an answer that is shaped like a secret, so evidence that exists for
    one has another answer, or comes from an extractor that did not know the shape: both show in the comparison,
    which stays on this machine."""
    try:
        found = session_review_extract.extract(content, meta, run, agent_file)
    except SecretFound:
        blanked, text = without_answer(content)
        found = {**session_review_extract.extract(blanked, meta, run, agent_file), "final_text": text}
    return {str(key): value for key, value in json.loads(json.dumps(found)).items()}


@dataclass
class Versions:
    """The versions of one pass, read once each and only when a comparison needs them."""

    api: Api
    repo: str
    modules: Path = field(default_factory=lambda: Path(session_review_extract.__file__).resolve().parent)
    older: Callable[[Path, Path], list[Path]] = main_versions
    _agents: dict[str, str] = field(default_factory=dict)
    _folders: list[Path] | None = None
    _scratch: tempfile.TemporaryDirectory[str] | None = None

    def agent_file(self, sha256: str) -> str:
        """The version of the reviewer's instructions with this hash, or main's own when it never had one."""
        if not self._agents:
            text = main_text(self.api, self.repo, AGENT_PATH)
            self._agents = {"": text, sha256_text(text): text}
        current = self._agents[""]
        if sha256 not in self._agents:
            path = f"repos/{self.repo}/commits?sha=main&path={AGENT_PATH}&per_page={VERSIONS_READ}"
            commits = self.api("GET", path, None)
            for item in commits if isinstance(commits, list) else []:
                text = main_text(self.api, self.repo, AGENT_PATH, str(item["sha"]))
                self._agents[sha256_text(text)] = text
        return self._agents.get(sha256, current)

    def rebuild(self, content: bytes, log: ReviewerLog, published: Mapping[str, object]
                ) -> Iterator[Mapping[str, object]]:
        """The evidence of *content* by this checkout's extractor, then by each other version main had of it."""
        run, agent_file = facts(log, published), self.agent_file(str(published.get("agent_file_sha256") or ""))
        yield built(content, log.meta, run, agent_file)
        given = json.dumps({"log": content.decode("utf-8", "surrogateescape"), "meta": log.meta, "run": asdict(run),
                            "agent_file": agent_file})
        if self._folders is None:
            self._scratch = tempfile.TemporaryDirectory(prefix="session-review-versions-")
            self._folders = self.older(self.modules, Path(self._scratch.name))
        for folder in self._folders:
            found = _by_version(folder, given)
            if found is not None:
                yield found

    def close(self) -> None:
        """Delete the older versions."""
        if self._scratch is not None:
            self._scratch.cleanup()
