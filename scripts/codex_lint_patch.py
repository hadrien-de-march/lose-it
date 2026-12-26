"""Run Ruff on the Python destinations of a completed Codex apply_patch event, or on the file of a Claude Code edit.

Registered as the Codex PostToolUse hook for ``apply_patch`` by ``.codex/hooks.json``. The edit has already
happened, so a failure is feedback to the agent (exit 2), never a rollback. Ruff finds the configuration of each
file by walking up from that file, so a consumer whose Python lives in a subdirectory needs no knob.

Which files (plan row n21): a session may patch a file of another worktree of the same repository, so any
worktree of it is linted, each with its own configuration. The worktree is the one the path AS WRITTEN is in, and the
file it resolves to must be in that same worktree. A symlink that leaves it, for another worktree included, is refused
before Ruff runs: ``ruff --fix`` would rewrite a file the patch never named. A file of another repository is refused
too. A scratch file that is in no repository is not this repository's to lint, and is left alone.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDIT_TOOLS = ("Edit", "MultiEdit", "Write")
TOOLS = ("apply_patch", *EDIT_TOOLS)
# --force-exclude: without it Ruff rewrites an excluded (generated, vendored) file that is named on its command line.
# --exit-non-zero-on-fix and --show-fixes: Codex reads the output of a failed hook only, and must hear of a rewrite.
RUFF = ("ruff", "check", "--fix", "--force-exclude", "--exit-non-zero-on-fix", "--show-fixes")
# Claude Code writes an import in one edit and its first use in the next: F401 is reported, never fixed, in between.
EDIT_RUFF = (*RUFF, "--unfixable", "F401")
# Inherited from a caller that is itself a git command, any of these would answer for another repository.
GIT_LOCATION_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")


def patch_destinations(command: str) -> list[str]:
    """The file names an apply_patch body adds, updates or moves to, in order, without duplicates.

    Only header lines can name a destination: change content carries a leading space, plus or minus. Blanks around a
    header are dropped as Codex drops them: on both sides, but only at the end inside an update, where a leading space
    marks context. A move replaces the update path before it, which may no longer exist once the patch has run.
    """
    targets: list[str] = []
    updating = False
    # Split on LF only: str.splitlines also breaks on U+2028 and other separators that can sit inside added content.
    for raw in command.replace("\r\n", "\n").split("\n"):
        line = raw.rstrip() if updating else raw.strip()
        if line.startswith(("*** Add File: ", "*** Update File: ", "*** Delete File: ")):
            updating = line.startswith("*** Update File: ")
            if not line.startswith("*** Delete File: "):
                targets.append(line.split(": ", 1)[1])
        elif line.startswith("*** Move to: "):
            if not targets:
                raise ValueError("apply_patch move has no source")
            targets[-1] = line.removeprefix("*** Move to: ")
    return list(dict.fromkeys(targets))


def common_git_dir(folder: Path) -> Path:
    """The git directory every worktree of ``folder``'s repository shares; ValueError when git does not name one."""
    argv = ["git", "-C", str(folder), "rev-parse", "--path-format=absolute", "--git-common-dir"]
    env = {key: value for key, value in os.environ.items() if key not in GIT_LOCATION_ENV}
    done = subprocess.run(argv, capture_output=True, text=True, env=env, check=False)
    if done.returncode != 0 or not done.stdout.strip():
        raise ValueError(f"git rev-parse --git-common-dir exited {done.returncode} in {folder}: {done.stderr.strip()}")
    return Path(done.stdout.strip()).resolve()


def written_worktree(path: Path) -> Path | None:
    """The deepest folder above ``path`` that is a worktree (it holds ``.git``, or it is this hook's checkout), or None.

    The walk goes down from the filesystem's root and, once inside a worktree, stops at a symlinked folder: a link
    never chooses the worktree, it is only judged by where it leads."""
    found = None
    for folder in reversed(path.parents):
        if found is not None and folder.is_symlink():
            break
        if (folder / ".git").exists() or folder.resolve() == ROOT:
            found = folder
    return found


def worktree_of(written: Path, target: Path) -> Path | None:
    """The worktree of this repository whose Ruff run may take ``target``, the file ``written`` resolves to.

    None for a file in no repository. ValueError for a symlink across a worktree's edge, and for another repository."""
    problem = f"Python edit points outside this worktree: {target} (this hook's checkout is {ROOT})"
    found = written_worktree(written)
    if found is None:
        if written_worktree(target) is None:
            return None
        raise ValueError(f"{problem}; {written} is in no worktree itself and leads into one")
    root = found.resolve()
    target_worktree = written_worktree(target)  # not "is it under root": a nested worktree is, and is another one
    if target_worktree is None or target_worktree.resolve() != root:
        raise ValueError(f"{problem}; {written} is written in the worktree {root} and leads out of it")
    if root != ROOT and common_git_dir(root) != common_git_dir(ROOT):
        raise ValueError(f"{problem}; {root} is a worktree of another repository")
    return root


def lint_patch(command: str, cwd: Path) -> None:
    """Run ``ruff check --fix`` on the existing Python destinations of ``command``, once per worktree they are in.

    One refused destination stops the hook before any run. A file the configuration excludes is left alone; a file
    Ruff rewrote fails the run, so the agent is told which one and why. Every worktree is run before a failure is
    raised."""
    groups: dict[Path, list[str]] = {}
    for name in patch_destinations(command):
        if not name.endswith(".py"):
            continue
        target = (cwd / name).resolve()
        root = worktree_of(Path(os.path.abspath(cwd / name)), target)
        if root is not None and target.is_file():
            groups.setdefault(root, []).append(str(target))
    failure: subprocess.CalledProcessError | None = None
    for root, files in groups.items():
        try:
            # Ruff prints its diagnostics on stdout; Codex reads only stderr of a failed hook, so route them there.
            subprocess.run([*RUFF, "--", *files], cwd=root, stdout=sys.stderr, check=True)
        except subprocess.CalledProcessError as error:
            failure = failure or error
    if failure is not None:
        raise failure


def handle(event: dict[str, object]) -> None:
    """Validate one hook event and lint it; raise ValueError for anything that is not a PostToolUse of ``TOOLS``."""
    tool = event["tool_name"]
    if event["hook_event_name"] != "PostToolUse" or tool not in TOOLS:
        raise ValueError(f"unexpected hook event or tool: {event['hook_event_name']} {tool}")
    tool_input = event["tool_input"]
    cwd = Path(str(event["cwd"]))
    if not cwd.is_absolute():
        raise ValueError(f"relative event cwd: {cwd}")
    if tool in EDIT_TOOLS:
        lint_edit(tool_input, tool, cwd)
        return
    command = tool_input["command"] if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f"empty command on {tool}")
    lint_patch(command, cwd)


def pyproject_tools(project: Path) -> dict[str, object]:
    """The ``[tool]`` tables of a pyproject.toml; ValueError naming the file when it is not valid TOML."""
    try:
        tools = tomllib.loads(project.read_text(encoding="utf-8")).get("tool", {})
    except ValueError as error:
        raise ValueError(f"{project} is not valid TOML, so the edit was not linted: {error}") from error
    return tools if isinstance(tools, dict) else {}


def configured(target: Path, root: Path) -> bool:
    """Whether a Ruff configuration of the worktree ``root`` covers ``target``.

    Claude Code edits files in every repository that takes these hooks, one that never chose Ruff included: Ruff's
    default rules must not rewrite its code. In a pyproject.toml only a ``[tool.ruff]`` table is a configuration."""
    for folder in target.parents:
        if any((folder / name).is_file() for name in ("ruff.toml", ".ruff.toml")):
            return True
        project = folder / "pyproject.toml"
        if project.is_file() and isinstance(pyproject_tools(project).get("ruff"), dict):
            return True
        if folder == root:
            break
    return False


def in_another_repository(written: Path) -> bool:
    found = written_worktree(written)
    return found is not None and found.resolve() != ROOT and common_git_dir(found.resolve()) != common_git_dir(ROOT)


def lint_edit(tool_input: object, tool: object, cwd: Path) -> None:
    """Lint the one file an Edit, MultiEdit or Write names, when it is a configured Python file of this repository.

    Registered by ``.claude/settings.json`` (``agent_hooks.lint_edits``). An unused import is reported and kept. A
    session edits other repositories too: their files are left alone, where a patch that names one is refused."""
    name = tool_input.get("file_path") if isinstance(tool_input, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"empty file_path on {tool}")
    written = Path(os.path.abspath(cwd / name))
    target = written.resolve()
    if target.suffix != ".py" or not target.is_file() or in_another_repository(written):
        return
    root = worktree_of(written, target)
    if root is None or not configured(target, root):
        return
    try:
        subprocess.run([*EDIT_RUFF, "--", str(target)], cwd=root, stdout=sys.stderr, check=True)
    except FileNotFoundError as error:
        raise ValueError(f"{target} was not linted: ruff is not on PATH; install it, or set "
                         "`agent_hooks.lint_edits: false` in .hstack.yaml") from error


def main() -> int:
    try:
        handle(json.loads(sys.stdin.read()))
    except (ValueError, KeyError, OSError, TypeError, AttributeError, subprocess.CalledProcessError) as error:
        print(f"hstack edit lint: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
