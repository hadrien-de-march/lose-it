"""Hide the secrets of what an ask-first question shows, on the screen, on the phone and in the log (``ask_first.py``).

The patterns are those of the room's own masker (``hstack.agent_room.drivers.shell_exec``), which a hook cannot import:
a repository that runs the hook need not have the package. ``tests/test_ask_first_secrets.py`` fails when they differ.

The room hides the rest of the line after a secret. Here the shell words are known, so a secret hides the rest of ITS
word: a value of several words is one shell word and goes whole, and the address or the name the command deletes, which
the question is about, stays readable. A header's value and what follows ``curl -u`` or ``-b`` go whole, whatever they
look like. Not seen: a secret under a name that does not say so (``--data '{"x": "..."}'``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

REDACTED = "[redacted]"
TOKEN_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"),
    re.compile(r"\b\d{5,}(?::|%3[Aa])[A-Za-z0-9_-]{30,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bxai-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    re.compile(r"\b(?:glpat|tskey)-[A-Za-z0-9_-]{10,}"),
    re.compile(r"\b(?:hf|npm)_[A-Za-z0-9]{20,}"),
    re.compile(r"\b[rsp]k_(?:live|test)_[A-Za-z0-9]{10,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"),
    re.compile(r"(?i)\b(?:bearer|basic)[ \t]+\S[^\n]*"),
)
SECRET_NAME = r"[A-Za-z0-9_.-]*(?:pass|secret|token|credential|cookie|authori[sz]ation|[_.-]key|apikey)"
TAIL_RULES = (
    re.compile(rf"(?i)(--{SECRET_NAME}[A-Za-z0-9_-]*[ \t]+)\S[^\n]*"),
    re.compile(r"(?i)\b(pass(?:word|wd|phrase)?[ \t]+)\S[^\n]*"),
    re.compile(rf"(?im)\b({SECRET_NAME}[A-Za-z0-9_.-]*[\"']?[ \t]*(?:=>?|:)[ \t]*)\S[^\n]*"),
)
URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)\S*@")
# Forms the room's rules leave out: a value on the line after its name, and short names that need a separator.
_ALSO = (re.compile(rf"(?i)\b({SECRET_NAME}[A-Za-z0-9_.-]*[\"']?\s*(?:=>?|:)\s*)\S"),
         re.compile(r"(?i)\b((?:key|auth|pwd|sig|signature)[\"']?\s*[=:]\s*)\S"))
_NAME = re.compile(SECRET_NAME, re.IGNORECASE)
_SECRET_FLAG = re.compile(rf"(?i)--(?:{SECRET_NAME}[A-Za-z0-9_-]*|[\w-]*bearer)")
_HEADER_FLAG = re.compile(r"-[A-Za-z]*H|--(?:proxy-)?header")
_HEADER_WORD = re.compile(r"(-[A-Za-z]*?H|--(?:proxy-)?header=)([\s\S]+)")
_CURL_FLAG = re.compile(r"-[A-Za-z]*[uUb]|--(?:proxy-)?user")
_CURL_WORD = re.compile(r"(-[fgiklLsSv]*[uUb]|--(?:proxy-)?user=)[\s\S]+")
_WITH_HEADERS = frozenset({"curl", "gh", "wget"})
_SET_IN_LINE = re.compile(r"(?:^|[\s;&(])([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;&|\"'()]+)")
_SHORTEST_VALUE = 4


def set_in(command: str) -> tuple[str, ...]:
    """The values a command gives to variables whose name says secret. The shell reader puts a variable's value where
    the variable stands, so ``TOKEN=x; tool "$TOKEN"`` would show ``x`` as a bare word."""
    values = [value.strip("\"'") for name, value in _SET_IN_LINE.findall(command) if _NAME.search(name)]
    parts = {part for value in values for part in (value, *value.split())}  # unquoted, a value is several words
    known = [part for part in parts if len(part) >= _SHORTEST_VALUE and part[0] != "$"]
    return tuple(sorted(known, key=len, reverse=True))


def hidden_text(text: str, values: Iterable[str] = ()) -> str:
    """``text`` cut at its first secret, everything after it hidden; a URL keeps what follows its user part."""
    for value in values:
        text = text.replace(value, REDACTED)
    text = URL_CREDENTIALS.sub(lambda match: f"{match[1]}{REDACTED}@", text)
    starts = [match.start() for pattern in TOKEN_PATTERNS for match in pattern.finditer(text)]
    starts += [match.end(1) for rule in (*TAIL_RULES, *_ALSO) for match in rule.finditer(text)]
    return text[:min(starts)] + REDACTED if starts else text


def hidden_words(words: tuple[str, ...], values: tuple[str, ...] = ()) -> str:
    """The command that ``words`` make, each word's secret hidden."""
    return " ".join(_word(words[0], before, word, values) for before, word in zip(("", *words), words))


def _word(program: str, before: str, word: str, values: tuple[str, ...]) -> str:
    if _SECRET_FLAG.fullmatch(before):
        return REDACTED
    if program in _WITH_HEADERS:
        if _HEADER_FLAG.fullmatch(before):
            return _header(word)
        if attached := _HEADER_WORD.fullmatch(word):
            return attached[1] + _header(attached[2])
    if program == "curl":
        if _CURL_FLAG.fullmatch(before):
            return REDACTED
        if attached := _CURL_WORD.fullmatch(word):
            return attached[1] + REDACTED
    return hidden_text(word, values)


def _header(word: str) -> str:
    """A header keeps its name only: any of them can hold a key."""
    name, colon, _value = word.partition(":")
    return f"{name}: {REDACTED}" if colon else REDACTED
