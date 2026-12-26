"""Check that a Codex session in this checkout can find the procedures the operator's words name.

Two halves. The words: every phrase the prompt routing (``codex_prompt_workflow.py``) knows leads to a file that is
here, and each word of ``WORDS`` whose procedure is here leads to one. The skills: a new local ``codex app-server``
registers and enables each ``.codex/skills/<name>/SKILL.md`` of the repository; a skill of the same name installed for
the user proves nothing.

``python3 scripts/check_codex_discovery.py [--words]``: one line per phrase and skill, a missing one on stderr; exit 0
when all are found, 1 when one is missing, 2 when the check could not run. ``--words`` leaves out the second half, which
needs Codex installed.
"""
from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
from pathlib import Path

# An isolated interpreter (`python3 -I`) leaves out the script's folder: load the routing module from beside this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_prompt_workflow as routing  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DEADLINE_S = 45
#: Word -> the file whose presence makes the word due. A repository that takes neither the agent rules nor the
#: retrospective has no procedure for these words, and none is missing.
WORDS = {
    "kpi": "docs/agent-rules/trigger-kpi.md",
    "backlog": "docs/agent-rules/trigger-backlog.md",
    "retro": ".claude/commands/retrospective.md",
}
Row = tuple[bool, str]


def word_rows(root: Path) -> list[Row]:
    """One row per phrase of the policy, then one per word of ``WORDS`` that is due here."""
    rows: list[Row] = []
    for trigger in routing.policy_triggers(root):
        there = routing.present(trigger.source, root)
        rows += [(there, f'"{phrase}" -> {trigger.source}{"" if there else " (absent)"}') for phrase in trigger.phrases]
    for word, manual in WORDS.items():
        if (root / manual).is_file():
            source = routing.reference(word, root)
            rows.append((source is not None, f'word "{word}" -> {source or f"nothing, though {manual} is here"}'))
    return rows


def skill_rows(root: Path, entry: dict) -> list[Row]:
    """One row per repository skill, from the app-server's ``skills/list`` answer for ``root``, then the commands that
    have no skill (never a failure: the prompt routing finds a command by its name)."""
    if entry["errors"]:
        raise RuntimeError(f"skills/list reports errors: {entry['errors']}")
    enabled = {Path(row["path"]).resolve() for row in entry["skills"] if row["scope"] == "repo" and row["enabled"]}
    skills = sorted((root / ".codex/skills").glob("*/SKILL.md"))
    rows = [(path.resolve() in enabled, f"skill {path.parent.name}") for path in skills]
    names = {path.parent.name for path in skills}
    return rows + [(True, f"command {path.stem}: no Codex skill, found by its name")
                   for path in routing.command_files(root) if path.stem not in names]


def exchange(server: subprocess.Popen[str], request: dict) -> dict:
    """Send one JSON-RPC message and return its result; a notification (no ``id``) has none."""
    assert server.stdin is not None and server.stdout is not None
    server.stdin.write(json.dumps(request) + "\n")
    server.stdin.flush()
    if "id" not in request:
        return {}
    for raw in server.stdout:
        try:
            reply = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(f"{request['method']}: invalid app-server reply {raw[:200]!r}: {error}") from error
        if not isinstance(reply, dict):
            raise ValueError(f"{request['method']}: invalid app-server reply {raw[:200]!r}: not an object")
        if reply.get("id") == request["id"]:
            if "error" in reply:
                raise RuntimeError(f"{request['method']}: {reply['error']}")
            return reply["result"]
    raise RuntimeError(f"app-server stopped before it answered {request['method']}")


def _expired(signum: int, frame: object) -> None:
    raise TimeoutError(f"codex app-server did not list its skills within {DEADLINE_S} s")


def list_skills(root: Path) -> dict:
    """The ``skills/list`` entry of a new local app-server for ``root``; the server is ended either way."""
    signal.signal(signal.SIGALRM, _expired)
    with subprocess.Popen(["codex", "app-server", "--listen", "stdio://"], cwd=root, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as server:
        signal.alarm(DEADLINE_S)
        try:
            exchange(server, {"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "hstack-discovery", "version": "1"},
                "capabilities": {"experimentalApi": True}}})
            exchange(server, {"method": "initialized"})
            (entry,) = exchange(server, {"id": 2, "method": "skills/list",
                                         "params": {"cwds": [str(root)], "forceReload": True}})["data"]
            return entry
        finally:
            signal.alarm(0)
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:  # why: the answer is already read; only the server is left to end
                server.kill()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that Codex finds this checkout's procedures.")
    parser.add_argument("--words", action="store_true", help="check the operator's words only, without Codex")
    args = parser.parse_args(argv)
    try:
        rows = word_rows(ROOT)
        rows += [] if args.words else skill_rows(ROOT, list_skills(ROOT))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"check_codex_discovery: could not run: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    for found, text in rows:
        print(f"{'PASS' if found else 'MISSING'} {text}", file=sys.stdout if found else sys.stderr)
    return 0 if all(found for found, _text in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
