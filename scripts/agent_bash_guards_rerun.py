"""Full-rerun guard (qtp-reference-2026-12 a9): refuse a WHOLE suite or shard rerun when only failures need proving.

Re-proving a fix reruns only what failed: ``scripts/remote-tests.sh <the failing test files>``, never the whole suite
(a ``remote-tests.sh`` call with no file list) and never a whole ``deploy-candidate.yml`` dispatch. The rule table is
``DEFAULT_RULES`` plus the ``full_rerun_rules`` list of ``agent_bash_guards.json`` (``agent_hooks.full_rerun_rules``
in ``.hstack.yaml``, ``{"pattern": <regex>, "what": <text>}`` each), so a consumer adds its own whole-run commands.

Each rule is a regex matched from the START of every shell segment (split on ``;``, ``&&``, ``||``, ``|``, a
standalone ``&`` and newlines outside quotes) AFTER the segment's leading ``VAR=value`` words and its redirections
are removed and its quotes are resolved, so a ``-m`` commit message that names a script never matches and
``bash "scripts/remote-tests.sh"`` does. A command holding ``<<`` anywhere is in doubt and fails closed: every line is
ALSO checked with its quotes dropped, so a heredoc body line that reads as a whole run is refused like a command
(write such text to a file and pass ``-F <file>``, or set the override). A line continued with a backslash is also
read joined, and a redirection into a process substitution (``&> >(tee run.log)``) is also read removed. A segment
whose LEADING assignment words carry ``<PREFIX>_FULL_RUN_REASON="<why>"`` (any prefix, e.g. ``HSTACK_FULL_RUN_REASON``
or ``MY_APP_FULL_RUN_REASON``, a non-empty reason) passes and the override is logged, once per run; the same text in a
comment or an argument authorizes nothing. Targeted runs (a file list, ``--fails``, ``--row``, ``--for-hold`` without
``--whole-shards``) match no rule. The guard never raises: a bad rule is skipped with a note.
"""

from __future__ import annotations

import re
import shlex

OVERRIDE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*_FULL_RUN_REASON=(.+)", re.S)
# A quoted string or an escaped character is skipped whole, so a separator inside it never splits a segment.
_SHELL_PARTS = re.compile(r"""(?:\\.|"(?:\\.|[^"\\])*"|'[^']*')|(?P<sep>\|\||&&|;|\||\n|(?<![<>|])&(?!>))""", re.S)
# In a command in doubt (see _segments) quotes and escapes are dropped, and a substitution or group bracket breaks
# the line, so `$(bash scripts/remote-tests.sh)` in an unquoted heredoc body is checked as its own segment.
_QUOTING = re.compile(r"""['"\\]""")
_DOUBT_BREAKS = re.compile(r"[`(){}]")
_ASSIGNMENTS = re.compile(r"""^\s*(?:[A-Za-z_][A-Za-z0-9_]*=(?:"[^"]*"|'[^']*'|\S*)\s+)*""")
# The target is one whole shell word: quoted and escaped parts included, so `&>'test log'` leaves nothing behind.
_REDIRECTIONS = re.compile(
    r"""\s*(?:&>>?|\d*[<>]+&?)\s*(?:\\.|"(?:\\.|[^"\\])*"|'[^']*'|[^\s'"\\<>])+"""
)
# A redirection into a process substitution opens a bracket that _without_process_redirects follows to its close; a
# quoted or escaped part is one token, so a bracket inside it counts for nothing.
_PROCESS_REDIRECT_PARTS = re.compile(
    r"""(?:\\.|"(?:\\.|[^"\\])*"|'[^']*')|(?P<open>(?:&>>?|\d*[<>]+&?)\s*[<>]\()|.""", re.S)
# A continued line, up to its backslash. A line where a `#` starts a word is none: the shell continues no comment.
_CONTINUED = re.compile(r"^((?:[^#\n]|(?<=[^\s;&|()])#)*)\\\n", re.M)
# Ends the first half of a continued line that a doubt reading splits in two (see _views). It is white space to every
# rule here, so a cut half is refused exactly as before.
_CUT_MARK = "\x1f"
_SPACE_MARK = "\u2423"  # stands in for a space INSIDE one argument of `gh workflow run`, so a rule reads it as one word
_SHELL_WORDS = r"(?:(?:time|exec|env|command|bash|sh|zsh)\s+)*"
DEFAULT_RULES: tuple[tuple[str, str], ...] = (
    # No file list after the script: remote_tests.py then runs every shard of the suite.
    # Options that take a value are skipped with it; `--fails` and `--row` select failures and `--for-hold` the files
    # a merge hold asks for, so they never read as a whole run.
    (rf"^{_SHELL_WORDS}(?:\S*/)?remote-tests\.sh"
     r"(?:\s+(?:--(?:poll-seconds|timeout-minutes)(?:=|\s+)\S+|-(?!-(?:fails|row|for-hold)(?:=|\s|$))\S*))*\s*$",
     "runs the whole suite on every shard (no test file named)"),
    (rf"^{_SHELL_WORDS}(?:\S*/)?remote-tests\.sh(?=.*\s--whole-shards(?:\s|$))(?=.*\s--for-hold(?:\s|$))",
     "runs every shard that holds a test a merge hold asks for, which can be nearly the whole suite"),
    # Leading options (`--ref X`, `-R owner/repo`, `-f k=v`) may stand before the workflow name.
    (rf"^{_SHELL_WORDS}gh\s+workflow\s+run\s+"
     r"(?:(?:--(?:ref|repo|field|raw-field)(?:=|\s+)|-[RrfF]\s*)\S+\s+|--json\s+)*"
     r"(?!-)\S*deploy-candidate\.yml\b",
     "dispatches every shard of deploy-candidate"),
)
INSTEAD = ("Rerun ONLY the failures: `bash scripts/remote-tests.sh <the failing test files>` (or the consumer's "
           "`--fails` / `--row <id>` form). A full run truly needed passes with `<PREFIX>_FULL_RUN_REASON=\"<why>\"` "
           "in front of that command (logged).")


def compile_rules(extra: object) -> tuple[list[tuple[re.Pattern[str], str]], list[str]]:
    """``(compiled rules, notes)``: the defaults, then each well-formed rule of ``extra``; a bad one is a note."""
    rules = [(re.compile(pattern), what) for pattern, what in DEFAULT_RULES]
    notes: list[str] = []
    for index, item in enumerate(extra if isinstance(extra, list) else []):
        try:
            rules.append((re.compile(item["pattern"]), str(item["what"])))
        except (re.error, KeyError, TypeError) as exc:
            notes.append(f"full_rerun_rules[{index}] skipped ({type(exc).__name__}: {exc})")
    return rules, notes


def _split(command: str) -> list[str]:
    """``command`` split at the shell separators that stand outside quotes."""
    parts: list[str] = []
    start = 0
    for token in _SHELL_PARTS.finditer(command):
        if token.group("sep"):
            parts.append(command[start:token.start()])
            start = token.end()
    parts.append(command[start:])
    return parts


def _without_process_redirects(command: str) -> str:
    """``command`` without its redirections into a process substitution, each up to its closing bracket (an unclosed one
    to the end)."""
    kept: list[str] = []
    depth = 0
    for token in _PROCESS_REDIRECT_PARTS.finditer(command):
        text = token.group()
        if depth == 0 and token.group("open") is None:
            kept.append(text)
        elif token.group("open") is not None or text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
    return "".join(kept)


def _views(command: str) -> list[list[str]]:
    """The readings of ``command`` to check, each a list of segments: as written, and with its continued lines joined as
    the shell joins them; each also without its redirections into a process substitution; and the doubt readings when a
    ``<<`` appears.

    A heredoc body is literal text in which quotes and comments mean nothing, so the quote-aware split can misread
    which lines run (an apostrophe in a body opens a "quote" that swallows a later real command). Telling a body from
    a command means parsing openers and delimiters, which three review rounds showed is a bypass each time. So any
    ``<<`` (quoted or not, here-strings too) is doubt: every line, with its quotes and escapes dropped and broken at
    each substitution or group bracket, is checked as well. A reading only ever adds segments, so it refuses more and
    never less (a false refusal is the safe side); the leading ``<PREFIX>_FULL_RUN_REASON`` override still passes.
    One doubt reading splits each continued line in two and marks the first half with ``_CUT_MARK``; another joins those
    same lines, and never a comment with the line after it, so it holds every marked half as part of its whole line.
    """
    command = command.replace(_CUT_MARK, " ")  # one typed in the command is white space, never a mark
    texts = [command, command.replace("\\\n", "")]
    readings = [reading for text in texts for reading in (text, _without_process_redirects(text))]
    if "<<" in texts[1]:
        in_doubt = [_CONTINUED.sub(rf"\g<1>{_CUT_MARK}\n", command), _CONTINUED.sub(r"\g<1>", command), texts[1]]
        for bare in [_QUOTING.sub("", text) for text in in_doubt]:
            readings += [_DOUBT_BREAKS.sub("\n", text) for text in (bare, _without_process_redirects(bare))]
    return [[part.strip(" \t\r\n") for part in _split(reading)] for reading in dict.fromkeys(readings)]


def _keep_arguments_whole(words: list[str]) -> list[str]:
    """``words``, with the spaces inside each argument after ``gh workflow run`` marked, so ``-f 'note=a b'`` is one."""
    for index in range(len(words) - 2):
        if words[index:index + 3] == ["gh", "workflow", "run"]:
            return words[:index + 3] + [re.sub(r"\s", _SPACE_MARK, word) for word in words[index + 3:]]
    return words


def _core(segment: str) -> str:
    """The segment without its leading ``VAR=value`` words and its redirections, quotes resolved."""
    core = _REDIRECTIONS.sub("", _ASSIGNMENTS.sub("", segment, count=1)).strip()
    try:
        return " ".join(_keep_arguments_whole(shlex.split(core, comments=True)))
    except ValueError:
        return core  # an unterminated quote: match the raw text rather than skip the segment


def _leading_reason(segment: str) -> str | None:
    """The non-empty ``<PREFIX>_FULL_RUN_REASON`` value among the segment's LEADING assignment words, else None."""
    leading = _ASSIGNMENTS.match(segment)
    try:
        words = shlex.split(leading.group()) if leading else []
    except ValueError:
        return None  # an unterminated quote: no reason is read from it, so the run stays refused
    for word in words:
        found = OVERRIDE.fullmatch(word)
        if found is not None and found.group(1).strip():
            return found.group(1)
    return None


def _run_name(segment: str, matched: str, rules: list[tuple[re.Pattern[str], str]]) -> str:
    """What names the run of ``segment``: the text its rule ``matched``, read with the continued lines joined as the
    shell joins them, so ``--ref ma\\<newline>in`` is ``main`` in every reading (#7110)."""
    joined = _core(segment.replace("\\\n", ""))
    whole = next((found.group() for pattern, _ in rules if (found := pattern.match(joined))), matched)
    return " ".join(whole.replace(_SPACE_MARK, " ").split())


def check(command: str, rules: list[tuple[re.Pattern[str], str]]) -> tuple[list[str], list[tuple[str, str]]]:
    """``(refusals, overrides)``: why each unexcused segment is refused, and ``(segment, reason)`` of each override.

    Two authorized runs of one command are two overrides, while several readings of one run are one: a run counts as
    often as the reading that shows it most. A run is named by the text its rule matched, since what follows it (a
    redirection's rest, a continued argument) can differ from one reading to the next. The first half of a continued
    line is refused like any segment, but its reason is not an override of its own: it names the run by a cut text
    (``--timeout-minutes 3`` for ``30``), and the reading that joins the line holds the whole run (#7323).
    """
    refused: list[str] = []
    overrides: dict[str, list[tuple[str, str]]] = {}
    for view in _views(command):
        seen: dict[str, list[tuple[str, str]]] = {}
        for segment in view:
            core = _core(segment)
            hit = next(((found.group(), what) for pattern, what in rules if (found := pattern.match(core))), None)
            if hit is None:
                continue
            given = _leading_reason(segment)
            if given is None:
                refused.append(f"`{core[:120]}` {hit[1]}. {INSTEAD}")
            elif not segment.endswith(_CUT_MARK):
                seen.setdefault(_run_name(segment, hit[0], rules), []).append((segment, given))
        for run, entries in seen.items():
            if len(entries) > len(overrides.get(run, [])):
                overrides[run] = entries
    return list(dict.fromkeys(refused)), [entry for entries in overrides.values() for entry in entries]
