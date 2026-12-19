"""Recompute every weekday-date pair of a brief in Europe/Paris and name each wrong one (retro F20261123-c1b686, #21704).

The finding: on 2026-11-23 a session wrote "Fri 21" for a Saturday from memory, and a job trigger was repointed on it
(two failed launches). Its Action: "A weekday in any message or plan is computed (TZ=Europe/Paris date / python),
never written from memory". ``scripts/brief_lint.py`` calls :func:`weekday_defects` on every Agent brief.

Only UNAMBIGUOUS pairs are checked; anything else passes untouched (each case is pinned in
``tests/test_brief_lint.py``):
- a weekday (English ``Mon``/``Monday``, French ``lundi``) directly followed by a date: ``2026-12-07``, ``12-07``
  (the repo's MM-DD), ``7 Dec`` / ``7 December 2026`` / ``7 décembre``, ``Dec 7`` / ``December 7th, 2026``, or a bare
  day of the month (``Fri 21``, the incident's form);
- a date followed by its weekday in parentheses: ``2026-12-07 (Mon)``, ``12-07 (Monday)``.
A date with no year is read as the nearest such date to today in Europe/Paris (so ``Thu 01-01`` written on 12-30
reads the coming January). A bare day is read only when exactly one month (the previous, this or the next) puts it
within ``DAY_WINDOW`` days of today, and not when it opens a range (``Sat 5 – Sun 6 Dec``); otherwise it is ambiguous
and passes. A pair never spans a line break. A lowercase English name (``sat``, ``wed``: verbs), a weekday in a range
(``Mon-Fri``, ``Mon/Fri``), a time (``Wed 9:30``, ``Fri 21h``), an ISO week (``2026-W49``), a slashed or dotted date
(``12/07``, ``07.12``), an impossible date and a lone weekday or date are not pairs and pass.

Calibration: the 4,824 distinct Agent briefs of one development host's transcripts (2026-10-26..12-06) hold 434 pairs; the check
refuses 2 briefs, both with a real error (``Thu 11-20`` and ``Fri 11-21`` on 11-23, the incident itself;
``Sun 2026-12-07`` on 12-05), and no correct one.
"""

from __future__ import annotations

import datetime as dt
import re
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")
FINDING = "F20261123-c1b686, #21704"
#: A bare day of the month is read only within this many days of today (one week centred on it): consecutive months
#: put the same day at least 28 days apart, so at most one candidate falls inside. Calibrated on the 4,824 distinct Agent
#: briefs of one development host's transcripts, 2026-10-26..12-06: at +/- 13 days, ``Sat 5`` written on 11-12 for 5 December was read as 5 November.
DAY_WINDOW = 6
#: English names are matched Capitalized or UPPER (a lowercase ``sat``/``wed`` is a verb), French ones lowercase or
#: Capitalized; the first English name of each row is the one a refusal prints.
_DAY_NAMES_EN = (
    ("monday", "mon"),
    ("tuesday", "tues", "tue"),
    ("wednesday", "wed"),
    ("thursday", "thurs", "thur", "thu"),
    ("friday", "fri"),
    ("saturday", "sat"),
    ("sunday", "sun"),
)
_DAY_NAMES_FR = (
    "lundi",
    "mardi",
    "mercredi",
    "jeudi",
    "vendredi",
    "samedi",
    "dimanche",
)
_MONTH_NAMES_EN = (
    ("january", "jan"),
    ("february", "feb"),
    ("march", "mar"),
    ("april", "apr"),
    ("may",),
    ("june", "jun"),
    ("july", "jul"),
    ("august", "aug"),
    ("september", "sept", "sep"),
    ("october", "oct"),
    ("november", "nov"),
    ("december", "dec"),
)
_MONTH_NAMES_FR = (
    ("janvier",),
    ("février", "fevrier"),
    ("mars",),
    ("avril",),
    ("mai",),
    ("juin",),
    ("juillet",),
    ("août", "aout"),
    ("septembre",),
    ("octobre",),
    ("novembre",),
    ("décembre", "decembre"),
)


def _spellings(
    english: tuple[tuple[str, ...], ...], french: tuple[tuple[str, ...], ...]
) -> dict[str, int]:
    """Every accepted spelling of each name, mapped to its 0-based index."""
    found: dict[str, int] = {}
    for index, names in enumerate(english):
        found.update(
            {
                spelled: index
                for name in names
                for spelled in (name.capitalize(), name.upper())
            }
        )
    for index, names in enumerate(french):
        found.update(
            {spelled: index for name in names for spelled in (name, name.capitalize())}
        )
    return found


WEEKDAYS = _spellings(_DAY_NAMES_EN, tuple((name,) for name in _DAY_NAMES_FR))
MONTHS = {
    spelled: index + 1
    for spelled, index in _spellings(_MONTH_NAMES_EN, _MONTH_NAMES_FR).items()
}


def _alternation(names: dict[str, int]) -> str:
    """The names as one regex alternation, longest first so ``Monday`` is never read as ``Mon``."""
    return "|".join(sorted(map(re.escape, names), key=len, reverse=True))


_FULL_NAMES = {row[0] for row in _DAY_NAMES_EN} | set(_DAY_NAMES_FR)
_FULL_DAYS = {
    name: index for name, index in WEEKDAYS.items() if name.lower() in _FULL_NAMES
}
_SHORT_DAYS = {
    name: index for name, index in WEEKDAYS.items() if name not in _FULL_DAYS
}
#: A period follows only an abbreviation (``Mon.``): after a full name it ends a sentence (``Saturday.``).
_WD = rf"(?:{_alternation(_FULL_DAYS)}|(?:{_alternation(_SHORT_DAYS)})\.?)(?![^\W\d_])"
_MON = rf"(?:{_alternation(MONTHS)})(?![^\W\d_])\.?"
#: Spaces on ONE line: a pair never spans a line break (``Saturday.`` then a list item ``5.``).
_SP = r"[ \t\u00a0]+"
_YEAR = r"(?:19|20)\d{2}(?![\d:])"
_ORD = r"(?:st|nd|rd|th|er)?"
#: The date forms, each with its own named groups; the order matters (``7 Dec`` before the bare day ``7``).
_DATE = (
    r"(?P<iso_y>\d{4})-(?P<iso_m>\d{2})-(?P<iso_d>\d{2})(?![\d-])"
    rf"|(?P<dm_d>\d{{1,2}}){_ORD}{_SP}(?P<dm_m>{_MON})(?:,?{_SP}(?P<dm_y>{_YEAR}))?"
    rf"|(?P<md_m>{_MON}){_SP}(?P<md_d>\d{{1,2}}){_ORD}(?![\d:])(?:,?{_SP}(?P<md_y>{_YEAR}))?"
    r"|(?P<num_m>\d{1,2})-(?P<num_d>\d{1,2})(?![\d/-]|\.\d)"
)
#: A bare day is not a time (``9:30``, ``21h``), a count (``5%``), a decimal, nor the start of a range whose month
#: comes after its end (``Sat 5 – Sun 6 Dec``, ``Sat 12 to Sun 13 Dec``).
_RANGE = r"[ \t]*(?:[–—&-]|(?:to|through|until|and|au|et)\b)"
#: An hour with AM/PM (``Tue 9 am``, ``Tue 9 P.M.``) is a time, not a bare day (#24186 LOW).
_AMPM = r"[ \t\u00a0]*[aApP]\.?[mM](?![^\W\d_])"
_BARE_DAY = rf"(?P<day>\d{{1,2}}){_ORD}(?![^\W_]|[:/%-]|\.\d|{_RANGE}|{_AMPM})"
#: ``<weekday> <date>``; the weekday is not the end of a range (``Mon-Fri``, ``Mon/Fri``) nor inside a word.
WEEKDAY_THEN_DATE = re.compile(
    rf"(?<![\w/–-])(?P<wd>{_WD}),?{_SP}(?:the{_SP})?(?:{_DATE}|{_BARE_DAY})"
)
#: The text before a weekday that makes it the END of a weekday-only range, whatever the spacing around its dash or
#: slash (``Mon – Fri 12-08``, ``Mon—Fri 12-08``, ``Mon / Fri 12-08``): its date is the range's, not its weekday's.
_RANGE_HEAD = re.compile(rf"{_WD}[ \t\u00a0]*(?:[–—/&-]|(?:to|through|until)\b)[ \t\u00a0]*$")
#: ``<date> (<weekday>)``.
DATE_THEN_WEEKDAY = re.compile(
    rf"(?<![\w/-])(?:{_DATE})[ \t]*\([ \t]*(?P<wd>{_WD})[ \t]*\)"
)


def paris_today(instant: dt.datetime | None = None) -> dt.date:
    """Today's date in Europe/Paris at ``instant`` (now when None); a naive instant is refused, never guessed."""
    moment = dt.datetime.now(dt.UTC) if instant is None else instant
    if moment.tzinfo is None:
        raise ValueError(f"brief_lint_weekday: the instant {moment} has no time zone")
    return moment.astimezone(PARIS).date()


def _safe_date(year: int, month: int, day: int) -> dt.date | None:
    """The calendar date, or None when it does not exist (``02-30``, month 13)."""
    try:
        return dt.date(year, month, day)
    except ValueError:
        return None


def nearest_date(month: int, day: int, today: dt.date) -> dt.date | None:
    """The ``month``-``day`` nearest ``today`` (last, this or next year); None when no such date exists."""
    candidates = [
        _safe_date(year, month, day)
        for year in (today.year - 1, today.year, today.year + 1)
    ]
    valid = [found for found in candidates if found is not None]
    return min(valid, key=lambda found: abs((found - today).days)) if valid else None


def bare_day_date(day: int, today: dt.date) -> dt.date | None:
    """The one date with day-of-month ``day`` within DAY_WINDOW days of ``today``; None when none is."""
    first = today.replace(day=1)
    months = [
        (first - dt.timedelta(days=1)).replace(day=1),
        first,
        (first + dt.timedelta(days=32)).replace(day=1),
    ]
    near = [
        found
        for found in (_safe_date(start.year, start.month, day) for start in months)
        if found is not None and abs((found - today).days) <= DAY_WINDOW
    ]
    return near[0] if len(near) == 1 else None


def _with_year(
    year: str | None, month: int, day: int, today: dt.date
) -> dt.date | None:
    """An explicit year is read as written; a missing one is the nearest such date to ``today``."""
    return (
        _safe_date(int(year), month, day) if year else nearest_date(month, day, today)
    )


def matched_date(match: re.Match[str], today: dt.date) -> dt.date | None:
    """The date one pair names, or None when it names no unambiguous calendar date."""
    group = match.group
    if group("iso_y"):
        return _safe_date(int(group("iso_y")), int(group("iso_m")), int(group("iso_d")))
    if group("dm_d"):
        return _with_year(
            group("dm_y"), MONTHS[group("dm_m").rstrip(".")], int(group("dm_d")), today
        )
    if group("md_d"):
        return _with_year(
            group("md_y"), MONTHS[group("md_m").rstrip(".")], int(group("md_d")), today
        )
    if group("num_m"):
        return nearest_date(int(group("num_m")), int(group("num_d")), today)
    return bare_day_date(int(group("day")), today)


def _defect(written: str, claimed: int, actual: dt.date) -> str:
    """The refusal for one wrong pair: what was written, the date read, and its real weekday."""
    return (
        f"`{written}` names {actual.isoformat()}, a {_DAY_NAMES_EN[actual.weekday()][0].capitalize()} in Europe/Paris, not a "
        f'{_DAY_NAMES_EN[claimed][0].capitalize()}: compute every weekday (`python3 -c "import datetime; '
        f"print(datetime.date({actual.year}, {actual.month}, {actual.day}).strftime('%A'))\"`), never write it from "
        f"memory ({FINDING})"
    )


def weekday_defects(text: str, today: dt.date | None = None) -> list[str]:
    """One defect per distinct wrong weekday-date pair of ``text``, read against ``today`` (Paris today when None)."""
    reference = paris_today() if today is None else today
    defects: list[str] = []
    for pattern in (WEEKDAY_THEN_DATE, DATE_THEN_WEEKDAY):
        for match in pattern.finditer(text):
            if pattern is WEEKDAY_THEN_DATE and _RANGE_HEAD.search(text, 0, match.start()):
                continue  # the end of a weekday-only range (#24186 LOW)
            named = matched_date(match, reference)
            claimed = WEEKDAYS[match.group("wd").rstrip(".")]
            defect = (
                None
                if named is None or named.weekday() == claimed
                else _defect(match.group(0), claimed, named)
            )
            if defect is not None and defect not in defects:
                defects.append(defect)
    return defects
