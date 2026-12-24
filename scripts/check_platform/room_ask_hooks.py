"""``host`` rows ``room_ask/hook/<runtime>``: does each agent runtime on this host carry its ask hook?

OPERATOR ORDER 2026-12-09 ~08:35 Paris, verbatim: *"another if the questions are not reported in telegram"*. A
session's question to the operator reaches the room, hence Telegram, only through its runtime's ask hook
(``docs/agent-room.md``, "Questions to the operator"): Claude Code's ``PreToolUse`` hook on ``AskUserQuestion`` in
its ``settings.json`` (``hstack room ask-hook install``), Codex's top-level ``notify`` in ``config.toml`` (``hstack
room ask-notify install codex``), Grok's hook file ``hstack-room-ask.json`` in ``~/.grok/hooks`` (``hstack room
ask-notify install grok``). A runtime without it asks in its own window only, and nothing said so.

One row per runtime, read-only (it never installs anything); the formats are those ``hstack.agent_room.ask_install``
and ``hstack.agent_room.ask_notify_install`` write (this board imports nothing from hstack; change both together):

- FAIL when the runtime's configuration folder exists on this host and its hook is absent, or names a program that
  does not exist (a deleted CLI build): every question its sessions ask would stay in their own window, which is
  the miss the operator ordered a FAIL for, and one install command repairs it (so FAIL, not WARN);
- PASS when the hook is there and its program exists; NA when the runtime is not on this host;
- UNKNOWN when its configuration cannot be read or parsed.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from check_platform.context import Context
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status, unknown_row

SECTION = "host"
ROW_PREFIX = "room_ask/hook/"
#: What every ask hook runs after the hstack program (``hstack room ask-hook``, ``hstack room ask-notify <rt>``).
CLAUDE_WORDS, NOTIFY_WORDS = ("room", "ask-hook"), ("room", "ask-notify")
#: How another Codex notify program names the notify argv it chains (:func:`chained_argvs`).
PREVIOUS_NOTIFY = "--previous-notify"
TARGET = "the runtime's ask hook is installed and its program exists, so its sessions' questions reach Telegram"

Json = dict[str, object]


@dataclass(frozen=True)
class Runtime:
    """One agent runtime: its configuration folder, the file holding its hook, how to read the hook's argv words,
    and the command that installs it."""

    name: str
    folder: Path
    file: Path
    hook_argvs: Callable[[Path], list[list[str]]]
    install: str


def _json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"{path}: {type(exc).__name__}: {exc}") from exc


def _groups(data: object, matcher: str) -> list[Json]:
    """The hook entries of ``data["hooks"]["PreToolUse"]`` groups whose matcher is ``matcher``."""
    hooks = data.get("hooks") if isinstance(data, dict) else None
    groups = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    found: list[Json] = []
    for group in groups if isinstance(groups, list) else []:
        if isinstance(group, dict) and group.get("matcher") == matcher and isinstance(group.get("hooks"), list):
            found += [hook for hook in group["hooks"] if isinstance(hook, dict) and hook.get("type") == "command"]
    return found


def claude_argvs(path: Path) -> list[list[str]]:
    """The argv words of each ``AskUserQuestion`` command hook in Claude's ``settings.json``."""
    argvs = []
    for hook in _groups(_json(path), "AskUserQuestion"):
        try:
            argvs.append(shlex.split(str(hook.get("command", ""))))
        except ValueError as exc:
            raise MeasureError(f"read {path}", f"{path}: an AskUserQuestion command does not parse: {exc}") from exc
    return argvs


def codex_argvs(path: Path) -> list[list[str]]:
    """Codex's top-level ``notify`` argv, the only program it runs at a turn's end, then each argv it chains."""
    try:
        notify = tomllib.loads(path.read_text(encoding="utf-8")).get("notify")
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"{path}: {type(exc).__name__}: {exc}") from exc
    return chained_argvs([str(word) for word in notify]) if isinstance(notify, list) else []


def chained_argvs(argv: list[str]) -> list[list[str]]:
    """``argv``, then every notify argv it chains through ``--previous-notify <JSON array>``, depth first.

    Another notify program can take Codex's one ``notify`` slot and keep the argv it replaced as that argument: the
    Codex Computer Use client did so on 2026-12-15 (``SkyComputerUseClient turn-ended --previous-notify '[<hstack>,
    "room", "ask-notify", "codex", ...]'``) and runs it with the same payload at each turn end (checked with a probe
    program that day). The ask hook kept there still runs, so it counts as installed.
    The installer's ``ask_notify_install.chained_argvs`` reads the same shape."""
    found = [argv]
    if not argv or shutil.which(argv[0]) is None:  # a parent that cannot launch never runs what it chains
        return found
    for flag, value in zip(argv, argv[1:], strict=False):
        inner = _json_words(value) if flag == PREVIOUS_NOTIFY else None
        if inner:
            found.extend(chained_argvs(inner))
    return found


def _json_words(text: str) -> list[str] | None:
    """``text`` as a JSON array of words, else ``None``."""
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if not isinstance(value, list) or not all(isinstance(word, str) for word in value):
        return None
    return value


def grok_argvs(path: Path) -> list[list[str]]:
    """The program and arguments of each ``ask_user_question`` command hook in Grok's hook file."""
    hooks = _groups(_json(path), "ask_user_question")
    return [[str(hook.get("command", "")), *map(str, hook.get("args", []) or [])] for hook in hooks
            if isinstance(hook.get("args", []), list)]


def runtimes(ctx: Context) -> list[Runtime]:
    """Claude, Codex and Grok, at the folders each one reads (``CLAUDE_CONFIG_DIR``, ``CODEX_HOME``); each install
    command names the very file its row reads, so the repair never writes to another profile."""
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or ctx.home / ".claude")
    codex = Path(os.environ.get("CODEX_HOME") or ctx.home / ".codex")
    grok = ctx.home / ".grok"
    settings, config, hooks = claude / "settings.json", codex / "config.toml", grok / "hooks" / "hstack-room-ask.json"
    return [Runtime("claude", claude, settings, claude_argvs,
                    f"hstack room ask-hook install --settings {shlex.quote(str(settings))}"),
            Runtime("codex", codex, config, codex_argvs,
                    f"hstack room ask-notify install codex --file {shlex.quote(str(config))}"),
            Runtime("grok", grok, hooks, grok_argvs,
                    f"hstack room ask-notify install grok --file {shlex.quote(str(hooks))}")]


def ours(argv: list[str], runtime: str) -> bool:
    """Whether ``argv`` runs this runtime's ask hook: ``<program> room ask-hook`` (Claude) or ``<program> room
    ask-notify <runtime>`` (Codex, Grok), matched word by word."""
    words = CLAUDE_WORDS if runtime == "claude" else (*NOTIFY_WORDS, runtime)
    return any(tuple(argv[index:index + len(words)]) == words for index in range(1, len(argv) - len(words) + 1))


def grade(runtime: Runtime) -> Row:
    """The row of one runtime."""
    row_id, evidence = f"{ROW_PREFIX}{runtime.name}", (str(runtime.file),)
    if not runtime.folder.is_dir():
        return Row(row_id, SECTION, Status.NA, f"{runtime.name} is not on this host (no {runtime.folder})",
                   "no target")
    hooks = [argv for argv in runtime.hook_argvs(runtime.file) if ours(argv, runtime.name)]
    if not hooks:
        text = (f"{runtime.name} has NO ask hook in {runtime.file}: its sessions' questions to the operator stay in "
                "their own window and never reach Telegram")
        return Row(row_id, SECTION, Status.FAIL, text[:VALUE_CHARS], TARGET, evidence,
                   action=f"`{runtime.install}` (idempotent, writes a backup), then restart that runtime's sessions")
    missing = [argv[0] for argv in hooks if shutil.which(argv[0]) is None]
    if len(missing) == len(hooks):
        text = (f"{runtime.name}'s ask hook cannot launch {missing[0]} (missing, not on PATH or not executable): no "
                "question reaches Telegram")
        return Row(row_id, SECTION, Status.FAIL, text[:VALUE_CHARS], TARGET, evidence,
                   action=f"`{runtime.install}` to point it at the stable hstack shim")
    shown = shlex.join([os.path.basename(hooks[0][0]), *hooks[0][1:4]])
    return Row(row_id, SECTION, Status.PASS, f"{runtime.name} ask hook installed ({shown})"[:VALUE_CHARS], TARGET,
               evidence)


def collect_hooks(ctx: Context) -> list[Row]:
    """One row per runtime; one runtime's unreadable configuration is its own UNKNOWN."""
    rows = []
    for runtime in runtimes(ctx):
        try:
            rows.append(grade(runtime))
        except MeasureError as exc:
            rows.append(unknown_row(f"{ROW_PREFIX}{runtime.name}", SECTION, TARGET, exc))
    return rows
