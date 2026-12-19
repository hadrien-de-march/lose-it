"""Strict reading of one JSON record (``strict_record``) and THE partial-tail rule (``is_partial_tail``), decided by
``json_prefix_state``, an iterative state machine over the JSON grammar, never by a decoder's error message.
"""

from __future__ import annotations

import codecs
import json
import math
import re
import sys
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import NoReturn

from claude_usage_json_markers import (  # re-exported: the gauge modules import these names from here
    DUPLICATE as DUPLICATE,
)
from claude_usage_json_markers import (
    NonJson as NonJson,
)
from claude_usage_json_markers import (
    first_non_json as first_non_json,
)
from claude_usage_json_markers import (
    marker_problem as marker_problem,
)
from claude_usage_json_markers import (
    pairs_hook,
)
from claude_usage_json_markers import (
    refuse_non_json as refuse_non_json,
)
from claude_usage_json_markers import (
    safe_text as safe_text,
)

VALUE, KEY_OR_CLOSE, KEY, COLON, COMMA_OR_CLOSE, VALUE_OR_CLOSE, DONE, CUT, CUT_IN_STRING = range(9)
#: ``_string``'s cut results: the end of the text inside a string's plain text, or inside one of its escapes.
_CUT_IN_TEXT, _CUT_IN_ESCAPE = -1, -2
_WS = " \t\n\r"
_LITERALS = {"t": "true", "f": "false", "n": "null"}
_ESCAPES = '"\\/bfnrtu'
_HEX = "0123456789abcdefABCDEF"
_DIGITS, _NONZERO = "0123456789", "123456789"
#: The number grammar ``-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?`` as a state machine: state -> (chars, next).
_NUMBER = {
    "start": (("-", "sign"), ("0", "zero"), (_NONZERO, "int")),
    "sign": (("0", "zero"), (_NONZERO, "int")),
    "zero": ((".", "dot"), ("eE", "exp")),
    "int": ((_DIGITS, "int"), (".", "dot"), ("eE", "exp")),
    "dot": ((_DIGITS, "frac"),),
    "frac": ((_DIGITS, "frac"), ("eE", "exp")),
    "exp": (("+-", "exp_sign"), (_DIGITS, "exp_digits")),
    "exp_sign": ((_DIGITS, "exp_digits"),),
    "exp_digits": ((_DIGITS, "exp_digits"),),
}
_NUMBER_ENDS = frozenset({"zero", "int", "frac", "exp_digits"})


class NotJsonPrefix(ValueError):
    """No characters appended to the text can make it valid JSON; the message names the position and why."""


class TooDeep(NotJsonPrefix):
    """The text nests containers deeper than ``MAX_JSON_DEPTH``: never an acceptable record, complete or not."""


#: THE nesting cap of a record (prefix recognizer AND decoder). Measured 2026-11-19: the deepest of 1,129,801 real
#: records nests 25 levels; the cap is max(256, 8 x 25).
MAX_JSON_DEPTH = 256


def json_prefix_state(text: str) -> str:
    """``"prefix"`` (a PROPER prefix of some valid JSON text), ``"string"`` (one ending inside a string's plain
    text), or ``"complete"`` (a complete JSON text); else ``NotJsonPrefix``."""
    stack: list[str] = []
    state, i = VALUE, 0
    while True:
        while i < len(text) and text[i] in _WS:
            i += 1
        if i == len(text):
            return "complete" if state == DONE else "prefix"
        state, i = _step(text, i, state, stack)
        if state in (CUT, CUT_IN_STRING):
            return "string" if state == CUT_IN_STRING else "prefix"


def _step(text: str, i: int, state: int, stack: list[str]) -> tuple[int, int]:
    """The next state and position from the non-blank character at ``i``."""
    ch = text[i]
    if state == COLON:
        return (VALUE, i + 1) if ch == ":" else _fail(i, "':' expected")
    if state == COMMA_OR_CLOSE:
        return _comma_or_close(ch, i, stack)
    if state in (KEY_OR_CLOSE, VALUE_OR_CLOSE) and ch == ("}" if state == KEY_OR_CLOSE else "]"):
        stack.pop()
        return _after_value(stack), i + 1
    if state in (KEY, KEY_OR_CLOSE):
        if ch != '"':
            return _fail(i, "a key string expected")
        return _after_string(text, i, COLON)
    if state in (VALUE, VALUE_OR_CLOSE):
        return _value(text, i, stack)
    return _fail(i, "data after a complete value")


def _comma_or_close(ch: str, i: int, stack: list[str]) -> tuple[int, int]:
    if ch == ",":
        return (KEY if stack[-1] == "{" else VALUE), i + 1
    if ch == ("}" if stack[-1] == "{" else "]"):
        stack.pop()
        return _after_value(stack), i + 1
    return _fail(i, "',' or the closing bracket expected")


def _value(text: str, i: int, stack: list[str]) -> tuple[int, int]:
    """A value starting at ``i``: a container opens, a scalar is read whole (or cut by the end of the text)."""
    ch = text[i]
    if ch in "{[":
        if len(stack) >= MAX_JSON_DEPTH:
            raise TooDeep(f"at character {i}: the JSON nests too deeply (deeper than {MAX_JSON_DEPTH} levels)")
        stack.append(ch)
        return (KEY_OR_CLOSE if ch == "{" else VALUE_OR_CLOSE), i + 1
    if ch == '"':
        return _after_string(text, i, _after_value(stack))
    if ch == "-" or ch in _DIGITS:
        end = _number(text, i)  # syntax only: the extractor that reads a number applies the digit limit
    elif ch in _LITERALS:
        end = _literal(text, i)
    else:
        return _fail(i, f"a value expected, got {ch!r}")
    return (CUT, i) if end is None else (_after_value(stack), end)


def _after_value(stack: list[str]) -> int:
    return COMMA_OR_CLOSE if stack else DONE


def _after_string(text: str, i: int, then: int) -> tuple[int, int]:
    """``then`` past the string opening at ``i``, or the cut state where the end of the text cuts it."""
    end = _string(text, i)
    if end < 0:
        return (CUT_IN_STRING if end == _CUT_IN_TEXT else CUT), i
    return then, end


def _string(text: str, i: int) -> int:
    """The index past the string opening at ``i``; ``_CUT_IN_TEXT`` or ``_CUT_IN_ESCAPE`` when the end of the text
    cuts it in its plain text or in an escape."""
    i += 1
    while i < len(text):
        ch = text[i]
        if ch == '"':
            return i + 1
        if ch == "\\":
            end = _escape(text, i + 1)
            if end is None:
                return _CUT_IN_ESCAPE
            i = end
        elif ord(ch) < 0x20:
            _fail(i, "a control character inside a string")
        else:
            i += 1
    return _CUT_IN_TEXT


def _escape(text: str, i: int) -> int | None:
    """The index past the escape whose letter is at ``i``; None when the end of the text cuts it."""
    if i == len(text):
        return None
    if text[i] not in _ESCAPES:
        _fail(i, f"invalid escape \\{text[i]}")
    if text[i] != "u":
        return i + 1
    digits = text[i + 1:i + 5]
    if any(d not in _HEX for d in digits):
        _fail(i, "a \\u escape needs four hex digits")
    return None if len(digits) < 4 else i + 5


def _number(text: str, i: int) -> int | None:
    """The index past the number at ``i``; None when the end of the text cuts it before it can end."""
    state = "start"
    while i < len(text):
        nxt = next((to for chars, to in _NUMBER[state] if text[i] in chars), None)
        if nxt is None:
            break
        state, i = nxt, i + 1
    if state in _NUMBER_ENDS:
        return i
    if i == len(text):
        return None
    return _fail(i, "not a JSON number")


def _literal(text: str, i: int) -> int | None:
    """The index past ``true``, ``false`` or ``null`` at ``i``; None when the end of the text cuts it."""
    word = _LITERALS[text[i]]
    got = text[i:i + len(word)]
    if not word.startswith(got):
        _fail(i, f"not the literal {word}")
    return None if len(got) < len(word) else i + len(word)


def _fail(i: int, why: str) -> NoReturn:
    raise NotJsonPrefix(f"at character {i}: {why}")


def is_partial_tail(raw: bytes) -> bool:
    """THE partial-tail rule: a line with no newline is the one still being appended (#3373, #3439) iff its text
    is a PROPER PREFIX of some valid JSON text (an incomplete UTF-8 sequence only inside a string)."""
    if raw.endswith(b"\n"):
        return False
    try:
        text, held = strict_utf8_prefix(raw)
        state = json_prefix_state(text)
    except (UnicodeDecodeError, NotJsonPrefix):
        return False
    # A withheld incomplete character can only continue a string's plain text: anywhere else every completion is
    # a non-ASCII character where JSON allows none.
    return state == "string" or (state == "prefix" and held == b"")


def strict_utf8(raw: bytes) -> str:
    """THE decode of transcript, metadata and snapshot bytes: strict UTF-8, never ``json.loads(bytes)``."""
    return raw.decode("utf-8")


#: RFC 3629's table: a lead byte range, the sequence length, and the range its SECOND byte must lie in.
_UTF8_LEADS = ((0xC2, 0xDF, 2, 0x80, 0xBF), (0xE0, 0xE0, 3, 0xA0, 0xBF), (0xE1, 0xEC, 3, 0x80, 0xBF),
               (0xED, 0xED, 3, 0x80, 0x9F), (0xEE, 0xEF, 3, 0x80, 0xBF), (0xF0, 0xF0, 4, 0x90, 0xBF),
               (0xF1, 0xF3, 4, 0x80, 0xBF), (0xF4, 0xF4, 4, 0x80, 0x8F))


def strict_utf8_prefix(raw: bytes) -> tuple[str, bytes]:
    """``strict_utf8`` of a line that may end mid-character: its text and the held-back bytes, which must be a
    proper PREFIX of a valid RFC 3629 sequence (``ED A0`` only begins a surrogate: refused)."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    text = decoder.decode(raw, final=False)
    held = decoder.getstate()[0]
    if held and not _utf8_prefix(held):
        raise UnicodeDecodeError("utf-8", raw, len(raw) - len(held), len(raw),
                                 "an incomplete sequence that no byte can complete (RFC 3629)")
    return text, held


def _utf8_prefix(held: bytes) -> bool:
    """Whether ``held`` is a proper prefix of one valid UTF-8 sequence (RFC 3629, surrogates excluded)."""
    rule = next((r for r in _UTF8_LEADS if r[0] <= held[0] <= r[1]), None)
    if rule is None or len(held) >= rule[2]:
        return False
    if len(held) > 1 and not rule[3] <= held[1] <= rule[4]:
        return False
    return all(0x80 <= byte <= 0xBF for byte in held[2:])


#: A text pre-filter looking for a key or value made of letters and ``-`` (``type``, ``custom-title``,
#: ``rateLimitType``) must also pass every line holding this: in JSON only a ``\\uXXXX`` escape can spell such a
#: character, so a line without it holds them literally or not at all.
JSON_UNICODE_ESCAPE = b"\\u"


def strict_json(text: str, exact: bool = False) -> object:
    """THE JSON decode of a record's text: a constant, a duplicated key or a number ``number_problem`` refuses is a
    ValueError naming its key path."""
    _within_depth(text)
    found: list[str] = []
    if exact:
        return json.loads(text, object_pairs_hook=pairs_hook(found), parse_constant=NonJson,
                          parse_float=_exact_number, parse_int=_exact_number)
    # Only a digit run past the limit can be an over-long integer: the per-integer hook (2x slower) runs then alone.
    long_int = re.search(rf"(?<![0-9])[0-9]{{{int_digit_limit() + 1}}}", text)
    loaded = json.loads(text, object_pairs_hook=pairs_hook(found), parse_constant=_marked(found),
                        parse_float=_checked_number(float, found),
                        parse_int=_checked_number(int, found) if long_int else None)
    if found:  # rare: only then walk the record for the marker's path
        refuse_non_json(loaded, "record")
    return loaded


#: The most digits a record's integer may carry, whatever ``PYTHONINTMAXSTRDIGITS`` says (CPython's default).
JSON_INT_DIGITS = 4300


def int_digit_limit() -> int:
    """THE integer digit limit: ``JSON_INT_DIGITS``, or the interpreter's own when lower (0 there: no limit)."""
    return min(filter(None, (JSON_INT_DIGITS, sys.get_int_max_str_digits())))


def number_problem(text: str) -> str | None:
    """THE range check of a JSON number's text: why converting it would change its value (an integer past the digit
    limit, a float overflow, a NONZERO number that underflows to 0), else None; a zero or a subnormal keeps it."""
    digits = text.lstrip("-")
    if digits.isdigit():
        limit = int_digit_limit()
        return f"is an integer of {len(digits)} digits, over the {limit}-digit limit" if len(digits) > limit else None
    value = float(text)
    if not math.isfinite(value):
        return "is beyond a float's range"
    nonzero = any(ch in _NONZERO for ch in digits.lower().partition("e")[0])
    return "is a nonzero number that underflows to 0 in a float" if value == 0 and nonzero else None


def _marked(found: list[str]) -> Callable[[str], NonJson]:
    """A constant hook: NaN or +-Infinity becomes a ``NonJson`` marker (noted in ``found``), named by its path."""
    def parse(name: str) -> NonJson:
        found.append(name)
        return NonJson(name)
    return parse


def _checked_number(convert: Callable[[str], object], found: list[str]) -> Callable[[str], object]:
    """A number hook converting with ``convert`` after ``number_problem``; a refused number becomes a ``NonJson``
    marker (noted in ``found``), so its field path is named."""
    def parse(text: str) -> object:
        problem = number_problem(text)
        if problem is None:
            return convert(text)
        found.append(text)
        return NonJson("" if convert is int else safe_text(text, 40), problem)
    return parse


def _exact_number(text: str) -> object:
    """A JSON number as an exact ``Decimal``; one beyond Decimal's range is a ``NonJson`` marker, so only the slot
    holding it is refused, by its field path."""
    try:
        return Decimal(text)
    except InvalidOperation:
        return NonJson(safe_text(text, 40), "is a number beyond Decimal's range")


def _within_depth(text: str) -> None:
    """``TooDeep`` when ``text`` nests deeper than ``MAX_JSON_DEPTH`` (``nesting_exceeds``, which no other rule can
    cut short), checked before ``json.loads`` so the decoder never recurses that deep."""
    if nesting_exceeds(text, MAX_JSON_DEPTH):
        raise TooDeep(f"the JSON nests too deeply (deeper than {MAX_JSON_DEPTH} levels)")


def nesting_exceeds(text: str, cap: int) -> bool:
    """Whether ``text`` opens more than ``cap`` containers at once, counting ``[`` and ``{`` outside strings (only
    string and escape state is tracked, so no earlier error can end it)."""
    if text.count("{") + text.count("[") <= cap:
        return False
    depth, in_string, escaped = 0, False, False
    for ch in text:
        if in_string:
            escaped, in_string = (False, True) if escaped else (ch == "\\", ch != '"')
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > cap:
                return True
        elif ch in "]}":
            depth -= 1
    return False


def strict_record(raw: bytes) -> object:
    """THE decode of one transcript or metadata record's bytes: ``strict_utf8``, then ``strict_json``."""
    return strict_json(strict_utf8(raw))
