"""Run Ruff on the Python destinations of a completed Codex apply_patch event.

Registered as the Codex PostToolUse hook for ``apply_patch`` by ``.codex/hooks.json``. The edit has already
happened, so a failure is feedback to the agent (exit 2), never a rollback. Ruff finds the configuration of each
file by walking up from that file, so a consumer whose Python lives in a subdirectory needs no knob.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ("apply_patch",)
# --force-exclude: without it Ruff rewrites an excluded (generated, vendored) file that is named on its command line.
# --exit-non-zero-on-fix and --show-fixes: Codex reads the output of a failed hook only, and must hear of a rewrite.
RUFF = ("ruff", "check", "--fix", "--force-exclude", "--exit-non-zero-on-fix", "--show-fixes")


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


def lint_patch(command: str, cwd: Path) -> None:
    """Run ``ruff check --fix`` on the existing Python destinations of ``command``, all inside ``ROOT``. A file the
    configuration excludes is left alone; a file Ruff rewrote fails the run, so the agent is told which one and why."""
    files = []
    for name in patch_destinations(command):
        if not name.endswith(".py"):
            continue
        target = (cwd / name).resolve()
        if not target.is_relative_to(ROOT):
            raise ValueError(f"Python edit points outside this worktree: {target}")
        if target.is_file():
            files.append(str(target))
    if files:
        # Ruff prints its diagnostics on stdout; Codex reads only stderr of a failed hook, so route them there.
        subprocess.run([*RUFF, "--", *files], cwd=ROOT, stdout=sys.stderr, check=True)


def handle(event: dict[str, object]) -> None:
    """Validate one hook event and lint it; raise ValueError for anything that is not a PostToolUse apply_patch."""
    tool = event["tool_name"]
    if event["hook_event_name"] != "PostToolUse" or tool not in TOOLS:
        raise ValueError(f"unexpected hook event or tool: {event['hook_event_name']} {tool}")
    tool_input = event["tool_input"]
    command = tool_input["command"] if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        raise ValueError(f"empty command on {tool}")
    cwd = Path(str(event["cwd"]))
    if not cwd.is_absolute():
        raise ValueError(f"relative event cwd: {cwd}")
    lint_patch(command, cwd)


def main() -> int:
    try:
        handle(json.loads(sys.stdin.read()))
    except (ValueError, KeyError, OSError, TypeError, AttributeError, subprocess.CalledProcessError) as error:
        print(f"hstack Codex edit lint: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
