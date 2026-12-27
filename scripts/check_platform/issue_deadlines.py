"""The deadlines an issue states in its title and its text: a word such as ``due`` or ``by``, then a date.

Read: ``due 2026-12-31``, ``by 31 December 2026``, ``deadline: Dec 31, 2026``, ``no later than``, ``expires on``. Never
read: a date in a code block, a blockquote, inline code, quotation marks or an HTML comment (somebody else's words, or
an example), and a date before the day the issue was opened (history). A date without its year is kept apart: which
year it means is never guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Final

_NAMES: Final = ("jan(?:uary)?", "feb(?:ruary)?", "mar(?:ch)?", "apr(?:il)?", "may", "june?", "july?", "aug(?:ust)?",
                 "sep(?:t(?:ember)?)?", "oct(?:ober)?", "nov(?:ember)?", "dec(?:ember)?")
_MONTH: Final = "(?P<month>" + "|".join(_NAMES) + r")\b\.?"
_DAY: Final = r"(?P<day>\d{1,2})(?:st|nd|rd|th)?\b"
_LEAD: Final = r"\b(?:due(?: on| by)?|deadline|by|before|until|no later than|expires?(?: on)?)[ \t*]*:?[ \t*]+"
_FORMS: Final = tuple(re.compile(_LEAD + form, re.IGNORECASE) for form in (
    r"(?P<year>\d{4})-(?P<number>\d{2})-(?P<day>\d{2})(?!\d)",
    _DAY + r"[ \t]+" + _MONTH + r"(?:,?[ \t]+(?P<year>\d{4})\b)?",
    _MONTH + r"[ \t]+" + _DAY + r"(?:,?[ \t]+(?P<year>\d{4})\b)?",
))
#: Somebody else's words: inline code, straight and curly quotation marks, an HTML comment.
_QUOTED: Final = re.compile(r"`[^`\n]*`|\"[^\"\n]*\"|“[^”\n]*”|«[^»\n]*»|<!--.*?-->", re.DOTALL)


@dataclass(frozen=True)
class Deadlines:
    """The dates an issue states, in order, and the mentions that name no day of a calendar."""

    days: tuple[date, ...] = ()
    unclear: tuple[str, ...] = ()


def own_words(title: str, body: str) -> str:
    """The title and the text without code, quotes and comments."""
    from _deferral_theme_close import body_prose  # noqa: PLC0415 - scripts/, the one reader of fences and blockquotes

    return _QUOTED.sub(" ", f"{title}\n{body_prose(body)}")


def _month(match: re.Match[str]) -> int:
    fields = match.groupdict()
    if fields.get("number"):
        return int(fields["number"])
    return next(n for n, name in enumerate(_NAMES, 1) if re.fullmatch(name, fields["month"], re.IGNORECASE))


def read(title: str, body: str, opened: date) -> Deadlines:
    """The deadlines of an issue opened on the day *opened*."""
    days: set[date] = set()
    unclear: list[str] = []
    text = own_words(title, body)
    for match in (found for form in _FORMS for found in form.finditer(text)):
        said = " ".join(match.group(0).split())
        if match["year"] is None:
            unclear.append(f"`{said}` names no year")
            continue
        try:
            day = date(int(match["year"]), _month(match), int(match["day"]))
        except ValueError:  # why: the row names the text as not judged, and is then no PASS
            unclear.append(f"`{said}` is no day of the calendar")
            continue
        if day >= opened:
            days.add(day)
    return Deadlines(tuple(sorted(days)), tuple(dict.fromkeys(unclear)))
