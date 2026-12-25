"""The zsh-form guard of the agent Bash hook: no expansion that only zsh can read.

Claude Code reads a Bash call with a bash grammar before it runs it. An expansion that only zsh knows leaves the call
unreadable, so the harness asks the operator for permission, even for a read-only wait. Measured on 2026-12-22 and
23 in one fleet: 62 permission questions, 40 of them for ``${(flags)name}``, 9 for ``${${name}...}`` and one for
``${name:h}``; the operator answered 14 of them after their command had already given up. This hook runs before that
question, so a refusal that names the bash form makes the agent rewrite the call and nobody is asked. The colon form is
left alone: bash reads ``${R:h:h}`` too, as a substring whose bounds are variables (founders' decision, 2026-12-23).

This is no security guard: it only refuses more, and a command it cannot follow is allowed (:func:`unread` says so). It
reads the text that a shell expands: single-quoted text, comments and heredoc bodies are left out.
"""

from __future__ import annotations

import re

import agent_bash_guards_shell as SHELL

OVERRIDE_KEY = "Zsh form override:"
#: How each form opens. No bash expansion opens so, whatever the flags are: ``${(j: :)x}`` holds a space. A match takes
#: only its own ``${``, so an expansion inside one that never ends is still looked at.
_FORMS = (
    ("a zsh parameter flag", re.compile(r"\$\{(?=[#=~^]*\()")),
    ("a nested zsh expansion", re.compile(r"\$\{(?=#?\$[{(])")),
)
_SHOWN = 60
_REFUSAL = ("`{form}` is {kind}: only zsh reads it, so Claude Code cannot read this command and would stop to ask the "
            "operator for permission. Write the bash form: `while IFS= read -r line; do ...; done < file` instead of "
            "`${{(f)...}}`, a second variable instead of an expansion inside another. Or put the loop in a script file "
            "and run that file by its path. When only zsh will do, add `Zsh form override: <reason>` to the call's "
            "description; it is logged, and the operator is asked.")


def _skip_quoted(command: str, i: int, escapes: bool) -> int:
    """The index just past the ``'`` that closes the text starting at ``i`` (``$'...'`` honours a backslash)."""
    while i < len(command) and command[i] != "'":
        i += 2 if escapes and command[i] == "\\" else 1
    return i + 1


def _starts_comment(command: str, i: int) -> bool:
    return command[i] == "#" and (i == 0 or command[i - 1] in " \t\n;&|(")


def _change_level(command: str, i: int, closers: list[str], double: list[bool]) -> None:
    """Open or close a level at ``i``: a ``$(``, a ``(`` outside double quotes, or a backquote, which closes its own
    level even inside double quotes."""
    ch = command[i]
    if ch == closers[-1] and (ch == "`" or not double[-1]):
        closers.pop()
        double.pop()
    elif ch == "`" or command.startswith("$(", i) or (ch == "(" and not double[-1]):
        closers.append("`" if ch == "`" else ")")
        double.append(False)


def expanded_text(command: str) -> str:
    """The part of ``command`` a shell expands: no single-quoted text, comment, or escaped character. Quotes start
    afresh inside each ``$(`` and each pair of backquotes, so ``"$(awk '...')"`` hides its awk program too."""
    out: list[str] = []
    closers, double, i = [""], [False], 0  # one entry per open level: what closes it, and is a double quote open there?
    while i < len(command):
        ch = command[i]
        if ch == "\\":
            i += 2
            continue
        if not double[-1] and ch == "'":
            i = _skip_quoted(command, i + 1, escapes=command[i - 1:i] == "$")
            continue
        if not double[-1] and _starts_comment(command, i):
            i = command.find("\n", i) if "\n" in command[i:] else len(command)
            continue
        if ch == '"':
            double[-1] = not double[-1]
        else:
            _change_level(command, i, closers, double)
        if command.startswith("$(", i):
            out.append(ch)
            i += 1  # the bracket goes with its dollar
        out.append(command[i])
        i += 1
    return "".join(out)


def _expansion(text: str, start: int) -> str | None:
    """The ``${...}`` that opens at ``start``, up to its own closing brace; None when only inner ones close. A brace
    inside a command substitution or backquotes belongs to that command. A bare brace given as a flag's separator does
    close it, as in zsh: ``"${(j:}:)x}"`` is an error there. Only an escaped one separates, and ``expanded_text`` has
    dropped it before this reads."""
    closers, double, i = ["}"], [False], start + 2
    while i < len(text):
        if text.startswith("${", i):
            closers.append("}")
            double.append(False)
            i += 1
        elif text[i] == '"':
            double[-1] = not double[-1]
        elif text[i] == "}" == closers[-1]:
            closers.pop()
            double.pop()
            if not closers:
                return text[start:i + 1]
        elif closers[-1] != "}" or text[i] == "`" or text.startswith("$(", i):
            _change_level(text, i, closers, double)
            i += text.startswith("$(", i)
        i += 1
    return None


def unread(command: str, prefix: str) -> str:
    """The hook's note (after its ``prefix``) that this guard could not look into ``command``; empty when it could, or
    when it had nothing to look for."""
    if "${" not in command:
        return ""
    try:
        SHELL.strip_heredocs(command)
    except SHELL.ShellReadError as exc:
        return f"{prefix}: note: the zsh-form guard could not read the command ({exc}); it let it pass."
    return ""


def refusal(command: str) -> str | None:
    """Why ``command`` is refused, or None: it holds a zsh-only expansion outside quotes that hide it. One that never
    ends is no form to rewrite. A command it cannot read passes; :func:`unread` says why."""
    if "${" not in command:
        return None
    try:
        text = expanded_text(SHELL.strip_heredocs(command))
    except SHELL.ShellReadError:
        return None
    for kind, pattern in _FORMS:
        for opening in pattern.finditer(text):
            if (form := _expansion(text, opening.start())) is not None:
                shown = form.replace("\r", r"\r").replace("\n", r"\n")  # one line, and a flag's own spaces stay
                return _REFUSAL.format(form=shown[:_SHOWN], kind=kind)
    return None
