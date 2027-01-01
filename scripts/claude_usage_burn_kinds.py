"""The declared activity classifier of ``audit``: one tool call -> one kind (hstack#4315).

A transcript record is classified by the tool calls it makes, from a DECLARED table (``RULES``): a tool name and,
for the tools that carry a command or a path, a pattern on that argument. The first rule that matches a call wins,
a call no rule matches is ``other`` and never guessed, and a record with no tool call at all is ``reply``. When one
record makes several calls its kind is the earliest of their kinds in ``KIND_ORDER``, so a mechanical call is never
hidden behind an ordinary one that happens to sit beside it. Only the kind is kept: the command, path and prompt
text are read to classify and then dropped (the transcript content is never printed).

The mechanical kinds are the ones a cheaper model or a script could do: disk and worktree upkeep, CI and job
polling, report tables, memory and state writes. ``code`` (reading and editing code, git, tests), ``other`` and
``reply`` are not mechanical.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from claude_usage_burn_model import JsonObject

DISK = "disk"
CI_POLL = "ci_poll"
REPORT = "report"
MEMORY = "memory"
CODE = "code"
OTHER = "other"
REPLY = "reply"

#: Precedence when one record makes calls of several kinds: the earliest here names the record.
KIND_ORDER: tuple[str, ...] = (DISK, CI_POLL, REPORT, MEMORY, CODE, OTHER, REPLY)
MECHANICAL: frozenset[str] = frozenset({DISK, CI_POLL, REPORT, MEMORY})

#: Tools whose argument text is the shell command (and its description).
_SHELL = frozenset({"Bash"})
#: Tools whose argument text is a file path.
_FILES = frozenset({"Read", "Edit", "Write", "NotebookEdit", "MultiEdit"})
#: Tools whose argument text is a search pattern and path.
_SEARCH = frozenset({"Grep", "Glob"})


@dataclass(frozen=True)
class Rule:
    """``kind`` when the call is one of ``tools`` and (given a ``pattern``) its argument text matches it."""

    kind: str
    tools: frozenset[str]
    pattern: re.Pattern[str] | None = None


def _rx(text: str) -> re.Pattern[str]:
    return re.compile(text, re.IGNORECASE)


#: One piece of a shell word: a whole quoted text, or one character outside quotes.
_PIECE = r"""(?:"[^"\n]*"|'[^'\n]*'|[^\s;&|()`"'])"""
_WORD = _PIECE + r"+"


def _options(valued: str, more: str = "") -> str:
    """The options before a program's name, and ``more``. A ``valued`` letter always takes the next word: read both
    ways, a chain of them would cost twice the time with each one."""
    return r"(?:\s+(?:-[" + valued + r"]\s+" + _WORD + r"|-(?![" + valued + r"](?:\s|$))" + _WORD + more + r"))*"


#: ``perl -e '...; exec @ARGV'``, which starts the words after its text, also with a block that names the first of them.
#: ``exec "cat", @ARGV`` starts cat. ``-n`` and ``-p`` read files instead.
_PERL = r"perl\s+-(?!\w*(?-i:[np]))\w*e\s+(?:" + "|".join(
    quote + r"(?:[^" + quote + r"\n]*;)?\s*exec\s*(?:\{[^{}" + quote + r"\n]*\}\s*)?\(?\s*@ARGV[^;" + quote
    + r"\n]*;?\s*" + quote
    for quote in "\"'") + r")(?:\s+[\d.]+)?"
#: The programs that start another one, each with the words it takes itself. The next word IS the program: ``nice git
#: diff <script>`` is git.
_LAUNCHERS = (
    r"(?:(?:" + _PIECE + r"*/)?(?:nohup|nice" + _options("n") + r"|time" + _options("fo") + r"|exec" + _options("a")
    + r"|timeout" + _options("ks") + r"\s+(?!-)" + _WORD + r"|env" + _options("uCP", r"|\w+=" + _PIECE + r"*")
    + r"|" + _PERL + r")\s+)*"
)
#: What may stand before a program: keywords, assignments, launchers.
_BEFORE = r"(?:(?:if|then|elif|else|do|while|until|!|\{)\s+|\w+=" + _PIECE + r"*\s+)*" + _LAUNCHERS
#: A shell and the options with which it runs what follows: ``-n``, alone or among other letters, and ``-o noexec`` only
#: read it, and with ``-s`` the commands come from stdin.
_SHELL_START = (
    r"(?:" + _PIECE + r"*/)?(?:ba|z)?sh\s+(?:(?:-(?!\w*(?-i:[ncs]))(?:\w*(?-i:o)\s+(?!noexec\b)\w+|\w+)"
    r"|--(?:login|no\w+|posix))\s+)*"
)
#: Where a program stands: at the start of a command, or of the text of a ``bash -c`` that stands there.
_COMMAND = (
    r"(?:^|[;&|(`\n])\s*" + _BEFORE
    + r"(?:" + _SHELL_START + r"""-(?!\w*(?-i:n))\w*(?-i:c)\s+(?:["']|(?!["']))\s*""" + _BEFORE + r")*"
)
#: A shell that runs the script named next.
_SHELL_PROGRAM = r"(?:" + _SHELL_START + r"(?:--\s+)?)?"
#: The folder of a script: quoted, half quoted or bare. A space belongs to it only inside quotes.
_FOLDER = r"""(?:""" + _PIECE + r"""*?(?:"[^"\n]*?|'[^'\n]*?)?/)?["']?"""
#: The commands that make, list or remove a worktree. The bare word is no sign of one: worktrees live under folders
#: named after it, so every command on a file there holds it. A script counts where a command RUNS it: ``git diff
#: scripts/worktree-claim.sh`` reads code. And ``worktree-assert.sh`` guards ordinary git work. A pattern is no
#: shell: a separator inside a quoted text still reads as the start of a command.
_WORKTREE_UPKEEP = (
    r"\bgit\b[^;&|\n]*?\sworktree\s+(add|list|lock|move|prune|remove|repair|unlock)\b"
    r"|" + _COMMAND + _SHELL_PROGRAM + _FOLDER
    + r"(?:worktree-(?!assert\.sh)[\w-]+|gc-[\w-]*worktree[\w-]*)\.sh\b"
)

# UNVALIDATED: the patterns are the 2026-11-14 Portfolio audit's, generalized (hstack#4315); an unmatched
# call reads ``other``, so a gap shows as a larger ``other`` share and is fixed by adding a rule here.
RULES: tuple[Rule, ...] = (
    Rule(DISK, _SHELL, _rx(
        _WORKTREE_UPKEEP + r"|\bdf -|\bdu -|diskutil|rm -rf|fstrim|clean-disk|\bfree disk|GiB free"
    )),
    Rule(CI_POLL, frozenset({"Monitor", "TaskOutput", "ScheduleWakeup"})),
    Rule(CI_POLL, _SHELL, _rx(
        r"gh (run|api|pr (checks|view|list|status)|workflow)\b|pr-merge-preflight|guarded-gh-pr-merge"
        r"|own_pr_review_state|queue_depth|orch_logs|\bsleep \d|(^|[;&|(]\s*)until\b|\bwhile true|\btail -f"
    )),
    Rule(REPORT, _SHELL, _rx(
        r"budget_report|claude_usage_burn|check-backlog|check_backlog|kpi_evolution|check-platform|\bkpi\b"
    )),
    Rule(MEMORY, _FILES, _rx(r"/memory/|MEMORY\.md|PROGRESS\.md|[/_-]state[-_.]")),
    Rule(CODE, _FILES | _SEARCH),
    Rule(CODE, _SHELL, _rx(r"\bgit\b|pytest|\bruff\b|\bmypy\b|\bpython3? |\bmake\b|\bnpm\b|\bcargo\b")),
)

def _kinds_reachable(tool: str) -> frozenset[str]:
    """The kinds a call of ``tool`` can get: its pattern rules' up to its first rule with no pattern, then that
    rule's kind, or ``other`` when it has none."""
    kinds: set[str] = set()
    for rule in RULES:
        if tool in rule.tools:
            kinds.add(rule.kind)
            if rule.pattern is None:
                return frozenset(kinds)
    return frozenset(kinds | {OTHER})


#: The only tools whose arguments are read, DERIVED from ``RULES`` (more than one reachable kind).
_ARGUMENT_TOOLS = frozenset(tool for rule in RULES for tool in rule.tools if len(_kinds_reachable(tool)) > 1)
#: The argument keys EACH tool reads, and only its own: a Bash call never reads ``path``, a Read never reads
#: NotebookEdit's ``notebook_path``.
_ARGUMENT_KEYS: dict[str, tuple[str, ...]] = {
    "Bash": ("command", "description"), "NotebookEdit": ("notebook_path",),
    **{tool: ("file_path",) for tool in ("Read", "Edit", "Write", "MultiEdit")},
}


def argument_keys(name: str) -> tuple[str, ...]:
    """The argument keys a call of ``name`` is classified by: its own, and none unless it is an argument tool."""
    return _ARGUMENT_KEYS.get(name, ()) if name in _ARGUMENT_TOOLS else ()


def _argument_text(name: str, arguments: JsonObject) -> str:
    """The text a rule's pattern reads: the tool's ``argument_keys``."""
    return " ".join(value for key in argument_keys(name) if isinstance(value := arguments.get(key), str))


def tool_use_kind(name: str, arguments: JsonObject) -> str:
    """The kind of ONE tool call: the first matching rule's, else ``other``."""
    text = _argument_text(name, arguments)
    for rule in RULES:
        if name in rule.tools and (rule.pattern is None or rule.pattern.search(text)):
            return rule.kind
    return OTHER


def tool_kinds_of(content: object) -> tuple[str, ...]:
    """The distinct kinds of the tool_use blocks in one message ``content``, in ``KIND_ORDER``."""
    found: set[str] = set()
    for block in content if isinstance(content, list) else []:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            name = block.get("name")  # its arguments read only where a rule reads them, field by field
            if not isinstance(name, str):  # checked before any set lookup: a list name is unhashable (r90)
                found.add(OTHER)
                continue
            arguments = block.get("input") if name in _ARGUMENT_TOOLS else {}
            found.add(tool_use_kind(name, arguments if isinstance(arguments, dict) else {}))
    return tuple(kind for kind in KIND_ORDER if kind in found)


def merge_kinds(*groups: Iterable[str]) -> tuple[str, ...]:
    """The union of kind tuples (one API message is logged on several lines), in ``KIND_ORDER``."""
    union = {kind for group in groups for kind in group}
    return tuple(kind for kind in KIND_ORDER if kind in union)


def call_kind(kinds: tuple[str, ...]) -> str:
    """The kind of a whole record: its earliest kind in ``KIND_ORDER``; ``reply`` when it made no tool call."""
    return kinds[0] if kinds else REPLY
