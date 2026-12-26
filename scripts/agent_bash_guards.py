#!/usr/bin/env python3
"""Claude Code PreToolUse hook (Bash): guards against starving or racing a shared host, and against showing a secret.

* search (hstack#5070, ``agent_bash_guards_search``): no ``find`` / ``grep -r`` / ``rg`` / ``ag`` over ``/``,
  ``$HOME`` or a configured heavy root (``agent_hooks.search_heavy_roots``, rendered into ``agent_bash_guards.json``);
* pgrep (hstack#4842, ``agent_bash_guards_pgrep``): no ``pgrep -f`` whose pattern matches its own command line;
* stash (hstack#4791, ``agent_bash_guards_stash``): no ``git stash``, in any form;
* secrets (hstack#6210, ``agent_bash_guards_secrets``): no ``env`` / ``printenv`` / ``docker inspect`` / env-file
  read whose output does not go straight into ``scripts/redact_env.py``;
* store (hstack#6212, ``agent_bash_guards_store``): no read of a value of the host's secret store (the Keychain, the
  secrets folder), which ``hstack secret run`` hands to the command that needs it; no override line;
* grants (hstack#6573, :func:`grant_refusal`): no command whose text spells a name of the Claude review grant
  ledger (a ``crg-`` slot label, the grant label, the approval line), none that sends a file holding the approval
  line to GitHub, and no GitHub issue, label, comment or API command holding a value the guard cannot read;
* zsh (``agent_bash_guards_zsh``): no expansion only zsh reads (``${(f)x}``, ``${x:h}``), which Claude Code cannot
  read either, so it would stop the session on a permission question to the operator;
* rerun (reference-consumer port, row a9, ``agent_bash_guards_rerun``): no whole-suite or whole-shard rerun (a
  ``remote-tests.sh`` call with no test file, a ``deploy-candidate.yml`` dispatch, a consumer's own rules from
  ``full_rerun_rules``) unless the segment carries ``<PREFIX>_FULL_RUN_REASON="<why>"``; the guard never raises.

A refusal exits 2 (Claude Code shows stderr to the agent and blocks the call) and names the safer form. A line of the
Bash call's ``description`` overrides one: ``Search scope override: <reason>``, ``Pgrep pattern override: <reason>``,
``Stash override: <reason>``, ``Secret-output override: <reason>``, and ``Grant ledger override: <reason>`` for the
doubts of the grants guard only (an unreadable value, prose about the ledger in a file). A non-empty reason allows the
call and appends one JSON line to ``bash-guard-overrides.jsonl`` beside the Agent effort gate's log
(``$HSTACK_AGENT_AUDIT_DIR``, default ``~/.hstack/agent-audit``). The first three protect the host from slow or racy
commands; they are NOT a security boundary, so an input or a command they cannot read is ALLOWED, with a note on stderr.
The secrets and store guards fail CLOSED: a command they cannot read that names what they refuse is refused. The grants
guard is defense in depth, not the security boundary (an agent acting under the founders' account could approve): it
reads the command text only and refuses on doubt.
"""

from __future__ import annotations

import glob
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TextIO

sys.path.append(str(Path(__file__).resolve().parent))

try:
    import agent_bash_guards_pgrep as PGREP  # the sibling directory is appended above
    import agent_bash_guards_rerun as RERUN
    import agent_bash_guards_search as SEARCH
    import agent_bash_guards_secrets as SECRETS
    import agent_bash_guards_stash as STASH
    import agent_bash_guards_store as STORE
    import agent_bash_guards_zsh as ZSH
    from agent_bash_guards_shell import ShellReadError, Simple, resolve_dir, simple_commands
except ModuleNotFoundError as _absent:
    # A half-synced repository. The hook is registered with ``onFailure: block``, so the exit 1 of an uncaught import
    # error would refuse EVERY Bash call, the one that restores the file included. The call goes on, as it did before
    # that field, and the session is told. Any other failure keeps its exit code and is refused.
    if __name__ != "__main__" or not str(_absent.name).startswith("agent_bash_guards"):
        raise
    _NOTE = (f"hstack/agent-bash-guards: scripts/{_absent.name}.py is missing in this repository, so this command was "
             "NOT inspected; run hstack sync to restore it")
    print(_NOTE, file=sys.stderr)
    print(json.dumps({"systemMessage": _NOTE}))
    sys.exit(0)

PREFIX = "hstack/agent-bash-guards"
ALLOW = 0
REFUSE = 2
CONFIG_NAME = "agent_bash_guards.json"
OVERRIDE_LOG_DIR_ENV = "HSTACK_AGENT_AUDIT_DIR"
OVERRIDE_LOG_NAME = "bash-guard-overrides.jsonl"
# A command holding none of these words cannot trip a guard, so it is not parsed at all.
_TRIGGERS = ("find", "bfs", "grep", "rg", "ag", "pgrep", "stash", "env", "set", "inspect", "declare", "typeset",
             "export")

# --- grants (hstack#6573) -------------------------------------------------------------------------------------------
# Founders' decision, 2026-12-16 (hstack#6573, comment 7770290894): an approval of Claude reviews is the founders' own
# GitHub comment, and they accepted that an agent acting under their account could post it. So this guard is defense
# in depth, never the security boundary. It reads the command TEXT and parses no shell: three review rounds each
# found a spelling a shell reader missed (a repository flag, quoted words, an attached short option). Doubt means
# refuse: a few honest commands are refused, a spelled ledger name never passes.
APPROVAL_WORD = "approve-claude-reviews"
# A slot label, the approval line, the grant label. The request label and the ledger's file names only START with
# the grant label's name, and whatever follows a label's name in a command is part of that name, so they do not match.
_LEDGER_NAME = re.compile(rf"crg-|{APPROVAL_WORD}|claude-review-grant(?![a-z0-9_-])")
# In a file: the line begins a line (a comment body) or a value (`"body": "\n/approve-..."`, quotes and backslashes
# already removed, so an escaped newline reads `n`). Anywhere else it is a sentence about the line.
_APPROVAL_BODY = re.compile(rf"(?:^|:)[\s﻿nrt]*/?{APPROVAL_WORD}", re.MULTILINE)
GRANT_OVERRIDE_KEY = "Grant ledger override:"
NO_OVERRIDE = ""
# `gh` as a word of its own (never the GH_TOKEN variable), or another way to reach the GitHub API.
_GITHUB_TOOL = re.compile(r"(?:^|[^a-z0-9])(?:gh|hub)(?:[^a-z0-9_]|$)|curl|wget|api\.github\.com")
# Reading the token of a named account is the one computed word that never counts: its value is not an argument.
_TOKEN_READ = re.compile(r"\$\(gh auth token[ a-z0-9_.-]*\)")
_LEDGER_SURFACES = ("issue", "label", "comment", "api")
# A variable, a command substitution, a brace expansion, redirected input, arguments built from input: anywhere.
_COMPUTED = ("$", "`", "{", "<", "xargs")
_PRODUCED_BEFORE = "|>"  # piped in, or written to a file, before the tool's name
_MAX_BASES = 16
_MAX_WILDCARD_PARTS = 2
_QUOTING = str.maketrans({"'": None, '"': None, "\\": None, "\t": " "})
_ESCAPE = re.compile(r"u\{([0-9a-f]{1,6})\}|u([0-9a-f]{4})|%([0-9a-f]{2})")
_NAME_BREAKS = re.compile(r"[\s=@,:;|&<>()]+")
_READ_BYTES = 1 << 20  # a GitHub comment holds 65,536 characters: a longer file is no comment body
_SPELLED = ("the command text spells `{word}`, a name of the Claude review grant ledger. An approval of Claude "
            "reviews is the founders' own GitHub comment, and a grant or a slot label is written by the review "
            "tooling only, never by an agent (founders' decision, 2026-12-16, hstack#6573). No override line allows "
            "it. Read the ledger with `hstack review-grant status` and code that holds the name with the Read tool; "
            "put a commit message that holds it in a file.")
_IN_FILE = ("`{path}`, named by this GitHub command, holds the approval line of Claude reviews. A file where that "
            "line begins a line, or a JSON or GraphQL value, is an approval: the founders' own to post, and no "
            "override line allows it (founders' decision, 2026-12-16, hstack#6573). When the file only writes about "
            "the line inside a sentence (a pull request body, a source file), add `Grant ledger override: <reason>` "
            "to the call's description; it is logged.")
_UNREADABLE = ("this GitHub command touches an issue, a label, a comment or the API and holds a value the guard "
               "cannot read from its text ({marks}): a word the shell computes, or input produced elsewhere. Agents "
               "never approve Claude reviews nor write the grant ledger (hstack#6573), so doubt is refused. Write "
               "the values out in the command; or, when it does not touch the grant ledger, add `Grant ledger "
               "override: <reason>` to the call's description; it is logged.")


def _readings(text: str) -> tuple[str, str]:
    """``text`` as GitHub may end up reading it, without parsing it: lower case (a label's case is ignored), line
    continuations joined, quotes and backslashes removed; then the same with the JSON / GraphQL ``\\uXXXX`` and URL
    ``%XX`` escapes decoded. Both are kept, so a decoding that eats a neighbour hides nothing."""
    folded = text.replace("\\\n", "").translate(_QUOTING).lower()
    return folded, _ESCAPE.sub(lambda m: chr(min(int(m[1] or m[2] or m[3], 16), 0x10FFFF)), folded).lower()


def ledger_word(text: str) -> str | None:
    """The first name of the grant ledger that ``text`` spells, in either of its readings."""
    return next((found[0] for reading in _readings(text) if (found := _LEDGER_NAME.search(reading))), None)


def _head_text(path: str) -> str | None:
    try:
        with open(path, "rb") as handle:
            return handle.read(_READ_BYTES).decode("utf-8", "replace")
    except OSError:
        return None  # the tool runs as the same user: a file the guard cannot open, it cannot send


def _matches(base: str, name: str) -> list[str]:
    """The paths ``name`` means under ``base``: itself when it exists (wildcard characters taken literally), else
    what its wildcards match. A name with wildcards in more than two parts is not walked: the hook stays fast."""
    literal = os.path.join(base, name)
    if os.path.exists(literal):
        return [literal]
    if sum(glob.has_magic(part) for part in name.split(os.sep)) > _MAX_WILDCARD_PARTS:
        return []
    return glob.glob(os.path.join(glob.escape(base), name))


def _named_files(plain: str, cwd: str) -> Iterator[tuple[str, str]]:
    """``(path, its first MiB as text)`` for each existing file the text names: a whole word, what follows ``=`` or
    ``@``, or what follows an attached short option (``-Fbody.md``). A relative name is read from ``cwd`` and from
    each directory the text names before it (``cd``, ``git -C``); wildcards are expanded."""
    # A working directory that does not exist resolves nothing: one check here, not one failed lookup per word.
    bases, seen = [cwd if os.path.isdir(cwd) else os.sep], set[str]()
    for piece in _NAME_BREAKS.split(plain):
        for name in filter(None, (piece, piece[2:] if piece.startswith("-") else "")):
            hits = [hit for base in bases[:] for hit in _matches(base, os.path.expanduser(name))]
            for path in map(os.path.normpath, hits):
                if os.path.isdir(path) and path not in bases and len(bases) < _MAX_BASES:
                    bases.append(path)
                elif os.path.isfile(path) and path not in seen and (content := _head_text(path)) is not None:
                    seen.add(path)
                    yield path, content


def grant_refusal(command: str, cwd: str = "/") -> tuple[str, str] | None:
    """``(why the command is refused, its override key or NO_OVERRIDE)``, or None: THE rule of the grants guard.

    It reads the command text with quotes and backslashes removed, in lower case, so no option spelling, quoting or
    flag order changes its answer:

    1. the text spells a ledger name (``_LEDGER_NAME``), as written or escape-decoded: refused whatever runs it,
       with no override;
    2. the text names a GitHub tool and a file that holds the approval line: refused; no override when the line
       begins a line or a value of the file (an approval), the logged override when a sentence only mentions it;
    3. the text names a GitHub tool and an issue, a label, a comment or the API, and holds a value the guard cannot
       read (a word the shell computes, redirected input, or something piped or written to a file before the
       tool's name): refused, with the logged override.

    Out of reach, by design: what a program or a script the command runs builds by itself, and a file the guard
    cannot find by the name the text gives it.
    """
    plain = command.replace("\\\n", "").translate(_QUOTING)
    text = plain.lower()
    if (word := ledger_word(text)) is not None:
        return _SPELLED.format(word=word), NO_OVERRIDE
    scan = _TOKEN_READ.sub("", text)
    tool = _GITHUB_TOOL.search(scan)
    if tool is None:
        return None
    about = ""
    for path, content in _named_files(plain, cwd):
        readings = _readings(content)
        if any(_APPROVAL_BODY.search(reading) for reading in readings):
            return _IN_FILE.format(path=path), NO_OVERRIDE
        if not about and any(APPROVAL_WORD in reading for reading in readings):
            about = path
    if about:
        return _IN_FILE.format(path=about), GRANT_OVERRIDE_KEY
    hidden = [mark for mark in _COMPUTED if mark in scan]
    hidden += [mark for mark in _PRODUCED_BEFORE if mark in scan[:tool.start()]]
    if hidden and any(surface in scan for surface in _LEDGER_SURFACES):
        return _UNREADABLE.format(marks=" ".join(hidden)), GRANT_OVERRIDE_KEY
    return None


def _guards(command: str, home: str, heavy: tuple[str, ...]) -> list[tuple[str, str, Callable[[Simple], str | None]]]:
    """``(name, override key, check)`` per guard, in the order a refusal names them."""
    return [
        ("search", SEARCH.OVERRIDE_KEY, lambda cmd: SEARCH.refusal(cmd, home, heavy)),
        ("pgrep", PGREP.OVERRIDE_KEY, lambda cmd: PGREP.refusal(cmd, command)),
        ("stash", STASH.OVERRIDE_KEY, STASH.refusal),
    ]


def audit_dir() -> Path:
    """The user-level audit directory the Agent effort gate also writes."""
    return Path(os.environ.get(OVERRIDE_LOG_DIR_ENV) or str(Path.home() / ".hstack" / "agent-audit"))


def heavy_roots(config: Path, home: str) -> tuple[tuple[str, ...], str]:
    """``(the configured heavy roots, absolute; a stderr note)``; an absent or unreadable config means none."""
    try:
        loaded = json.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return (), f"{PREFIX}: note: {config} is absent, so no heavy search roots are configured."
    except (OSError, ValueError) as exc:
        return (), f"{PREFIX}: note: {config} is unreadable ({exc}); no heavy search roots apply."
    roots = loaded.get("search_heavy_roots") if isinstance(loaded, dict) else None
    if not isinstance(roots, list) or not all(isinstance(r, str) and r for r in roots):
        return (), f"{PREFIX}: note: {config} has no list of strings at search_heavy_roots; none apply."
    return tuple(resolve_dir(r, "/", home) for r in roots), ""


def override_reason(description: object, key: str) -> str | None:
    """The reason of the first ``<key> <reason>`` line of the description (``''`` when empty), else None."""
    if not isinstance(description, str):
        return None
    for line in description.splitlines():
        stripped = line.strip()
        if stripped.startswith(key):
            return stripped[len(key):].strip()
    return None


def append_override(log: Path, entry: dict[str, object]) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def refusals(command: str, cwd: str, home: str, heavy: tuple[str, ...]) -> list[tuple[str, str, str]]:
    """``(guard, override key, reason)`` for the first refusal of each guard; raises ``ShellReadError``."""
    found: dict[str, tuple[str, str, str]] = {}
    for cmd in simple_commands(command, cwd, home):
        for name, key, check in _guards(command, home, heavy):
            reason = None if name in found else check(cmd)
            if reason is not None:
                found[name] = (name, key, reason)
    return list(found.values()) + _closed_refusals(command, cwd, home)


def _closed_refusals(command: str, cwd: str, home: str) -> list[tuple[str, str, str]]:
    """The guards that read the whole command text and never raise: all but zsh are closed on doubt."""
    grant, key = grant_refusal(command, cwd) or (None, NO_OVERRIDE)
    found = [("grants", key, grant), ("store", NO_OVERRIDE, STORE.refusal(command, cwd, home)),
             ("secrets", SECRETS.OVERRIDE_KEY, SECRETS.refusal(command, cwd, home)),
             ("zsh", ZSH.OVERRIDE_KEY, ZSH.refusal(command))]
    return [(name, line, reason) for name, line, reason in found if reason]


def _join(*parts: str) -> str:
    return " ".join(part for part in parts if part)


def _configured_rules(config: Path) -> tuple[object, list[str]]:
    """``(the config's full_rerun_rules, notes)``. An absent config is silent (a clean allowed call prints nothing;
    ``heavy_roots`` names it on the search path); an unreadable one leaves the default rules and says so."""
    try:
        return json.loads(config.read_text(encoding="utf-8")).get("full_rerun_rules"), []
    except FileNotFoundError:
        return None, []
    except (OSError, ValueError, AttributeError) as exc:
        return None, [f"{PREFIX}: note: cannot read full_rerun_rules from {config} ({type(exc).__name__}: {exc}); "
                      "using the default rules only."]


def _rerun_guard(command: str, config: Path, payload: dict[str, object],
                 log: Path) -> tuple[list[tuple[str, str, str]], str]:
    """``(refusals, note)`` of the full-rerun guard. It never raises: a crash allows the command with a stderr line.
    An override (``<PREFIX>_FULL_RUN_REASON`` in the segment) is logged here; no description line."""
    try:
        extra, notes = _configured_rules(config)
        rules, more = RERUN.compile_rules(extra)
        notes += more
        refused, overrides = RERUN.check(command, rules)
        for segment, reason in overrides:
            append_override(log, {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "guard": "rerun",
                                  "reason": reason, "session": payload.get("session_id"), "cwd": payload.get("cwd"),
                                  "command": SECRETS.logged_command(segment)[:500]})
        return [("rerun", "", reason) for reason in refused], "; ".join(notes)
    except Exception as exc:  # noqa: BLE001 -- a guard crash never blocks a command
        return [], f"{PREFIX}: note: the full-rerun guard failed ({type(exc).__name__}: {exc}); allowed unread."


def _settle(refused: list[tuple[str, str, str]], payload: dict[str, object], log: Path) -> tuple[int, str]:
    """Refuse the first refusal without a reasoned override; log each override; ``(code, message)``."""
    tool_input = payload.get("tool_input")
    description = tool_input.get("description") if isinstance(tool_input, dict) else None
    overridden: list[str] = []
    command = str(tool_input.get("command") if isinstance(tool_input, dict) else "")
    # Decided ONCE for the request: when a guard of secrets refused any part of it, the command may hold the very
    # value it guards, so EVERY entry (another guard's override too) logs its masked label, never the raw text.
    masked = any(name in ("secrets", "store") for name, _key, _reason in refused)
    logged = SECRETS.logged_command(command) if masked else command[:500]
    for name, key, reason in refused:
        given = override_reason(description, key) if key else None  # NO_OVERRIDE: no line allows it
        if given is None:
            return REFUSE, f"{PREFIX}: BLOCKED — {reason}"
        if not given:
            return REFUSE, f"{PREFIX}: BLOCKED — the `{key}` line has no reason; write one after the colon. {reason}"
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "guard": name, "reason": given,
                 "session": payload.get("session_id"), "cwd": payload.get("cwd"), "command": logged}
        try:
            append_override(log, entry)
        except OSError as exc:
            return REFUSE, f"{PREFIX}: BLOCKED — the {name} override could not be logged to {log}: {exc}. {reason}"
        overridden.append(name)
    return ALLOW, f"{PREFIX}: override logged to {log} for: {', '.join(overridden)}." if overridden else ""


def decide(raw: str, config: Path | None = None, log: Path | None = None) -> tuple[int, str]:
    """The exit code and the stderr message for one hook input."""
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return ALLOW, f"{PREFIX}: note: the hook input is not JSON ({exc}); allowed unread."
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return ALLOW, ""
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return ALLOW, f"{PREFIX}: note: tool_input.command is missing or not a string; allowed unread."
    home = os.path.normpath(os.environ.get("HOME") or str(Path.home()))
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    config, log = config or Path(__file__).resolve().parent / CONFIG_NAME, log or audit_dir() / OVERRIDE_LOG_NAME
    again, again_note = _rerun_guard(command, config, payload, log)
    if not any(word in command for word in _TRIGGERS):
        # The grants, secrets and rerun guards read EVERY command (``e''nv`` runs as ``env``), never this raw-text
        # fast path; the other guards keep it.
        closed = _closed_refusals(command, str(cwd), home) + again
        code, message = _settle(closed, payload, log) if closed else (ALLOW, "")
        return code, _join(message, ZSH.unread(command, PREFIX), again_note)
    heavy, note = heavy_roots(config, home)
    try:
        refused = refusals(command, str(cwd), home, heavy) + again
    except ShellReadError as exc:
        refused = _closed_refusals(command, str(cwd), home) + again
        if not refused:
            return ALLOW, _join(f"{PREFIX}: note: the command could not be read ({exc}); allowed unread.", note,
                                again_note)
    code, message = _settle(refused, payload, log)
    return code, _join(message, note, again_note)


def _ask_first(raw: str, message: str) -> dict[str, object]:
    """The stdout of a call no guard refused: the question of the ask-first rules, if one asks (hstack#7339), and the
    guards' own message. The module is read here, so its absence is said and stops nothing."""
    try:
        from ask_first import answer
        output = answer(json.loads(raw)) or {}
    except (ImportError, SyntaxError, ValueError) as exc:
        output = {"systemMessage": f"hstack/ask-first: not checked ({type(exc).__name__}: {exc}); run hstack sync"}
    said = _join(message, str(output.get("systemMessage") or ""))
    return {**output, "systemMessage": said} if said else output


def main(stdin: TextIO | None = None, stderr: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """Read one hook input and return the hook's exit code. The message goes to stderr; on an allowed call it also
    goes to stdout as a ``systemMessage``, since Claude Code shows a successful hook's stderr to nobody."""
    raw = (stdin or sys.stdin).read()
    code, message = decide(raw)
    if message:
        print(message, file=stderr or sys.stderr)
    output = _ask_first(raw, message) if code == ALLOW else None
    if output:
        print(json.dumps(output), file=stdout or sys.stdout)
    return code


if __name__ == "__main__":
    sys.exit(main())
