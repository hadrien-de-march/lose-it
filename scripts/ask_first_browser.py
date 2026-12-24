"""When a browser call pays, orders or signs (``ask_first.py``, rule ``browser-commit``).

A click carries a position, not a meaning. Three things in the call or in the session's transcript give it one:

* the call's own ``action_summary`` ("Click the Pay now button"), or the script text of a script call;
* the label of the element, when the call names it by ``ref`` and an earlier ``find`` or ``read_page`` printed it;
* the address of the page, which the browser tools print for each tab after every call.

It asks on a click whose words commit (pay, place the order, sign), on a click or Enter on a payment or signature page
unless its words name a field, and on a payment card number that is typed. It does not see a commitment that none of
the three names: a click by position, without a summary, on a page whose address says nothing, or any click of the
desktop control tools, which name neither page nor element.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator

_TAIL_BYTES = 400_000
_CLICKS = frozenset({"left_click", "double_click", "triple_click"})
_COMMITS = re.compile(
    r"\b(?:pay(?! ?(?:pal account|roll|ment (?:method|option)))|buy (?:now|it)|place (?:the |your |my )?order|"
    r"(?:complete|confirm|submit|finali[sz]e) (?:the |your |my |and )*(?:purchase|order|payment|booking|pay|transfer)|"
    r"(?:purchase|order) (?:now|button)|start (?:the |my )?subscription|send (?:the )?money|"
    r"sign (?:the |this )?(?:document|contract|agreement|here|now|and)|e-?sign|adopt and sign|"
    r"payer|acheter|commander|(?:valider|confirmer|passer) (?:la |le |ma |mon |et )*"
    r"(?:commande|paiement|payer|virement|achat)|signer)\b", re.IGNORECASE)
_NAMES_A_FIELD = re.compile(r"\b(?:field|input|box|checkbox|radio|dropdown|menu|tab|close|cookies?|address|country|"
                            r"cancel|back|scroll|focus|champ|annuler|retour|fermer)\b", re.IGNORECASE)
_COMMIT_PAGE = re.compile(
    r"https?://(?:checkout\.|pay\.|payments?\.|secure\.pay|[^/]*\.?(?:docusign|yousign|hellosign|universign|"
    r"signnow)\.[a-z]+/|[^/]*paypal\.com/(?:checkoutnow|webapps/hermes)|"
    r"[^/]+/(?:[^?#]*/)?(?:checkout|payment|paiement|place-?order|order/(?:review|confirm|pay))(?:[/?#.]|$))",
    re.IGNORECASE)
_SCRIPT_CLICKS = re.compile(r"\.click\(|\.submit\(|requestSubmit\(")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")


def commits(tool: str, data: dict[str, object], transcript: str, notes: list[str]) -> str:
    """What the call commits to, in a few words, or ``""``; ``notes`` gets what could not be read."""
    seen: str | None = None
    for name, step in _steps(tool, data):
        if _types_a_card(step):
            return "a payment card number is typed"
        words, clicks = _words_of(name, step)
        if not clicks:
            continue
        if seen is None:
            seen = _tail(transcript, notes)
        words = f"{words} {_label(str(step.get('ref') or ''), seen)}".strip()
        found = _COMMITS.search(words)
        if found:
            return f"“{_short(words, found.start())}”" + _on_page(step, seen)
        page = _address(step, seen)
        if _COMMIT_PAGE.match(page) and not _NAMES_A_FIELD.search(words):
            return f"a click on the page {page[:80]}"
    return ""


def _steps(tool: str, data: dict[str, object]) -> Iterator[tuple[str, dict[str, object]]]:
    """``(tool, input)`` of each step: a batch holds several."""
    actions = data.get("actions")
    if isinstance(actions, list):
        for action in actions:
            if isinstance(action, dict) and isinstance(action.get("input"), dict):
                yield str(action.get("name") or ""), action["input"]
    else:
        yield tool.split("__")[-1], data


def _words_of(name: str, step: dict[str, object]) -> tuple[str, bool]:
    """``(the words that name the action, whether it can commit)``."""
    said, action = str(step.get("action_summary") or ""), str(step.get("action") or "")
    if "javascript" in name:
        text = str(step.get("text") or "")
        return f"{said} {text}", _SCRIPT_CLICKS.search(text) is not None
    enters = action == "key" and str(step.get("text") or "").lower() in ("return", "enter")
    return said, action in _CLICKS or enters


def _types_a_card(step: dict[str, object]) -> bool:
    typed = [str(step.get("value") or "")] + ([str(step.get("text") or "")] if step.get("action") == "type" else [])
    return any(_luhn(re.sub(r"\D", "", found)) for text in typed for found in _CARD.findall(text)) or any(
        _luhn(re.sub(r"\D", "", match.group())) for text in typed for match in _CARD.finditer(text))


def _luhn(digits: str) -> bool:
    """The check every payment card number passes, on numbers that start as one."""
    if digits[:1] not in "23456" or not 13 <= len(digits) <= 19:
        return False
    doubled = (int(d) * 2 if at % 2 else int(d) for at, d in enumerate(reversed(digits)))
    return sum(value - 9 if value > 9 else value for value in doubled) % 10 == 0


def _tail(transcript: str, notes: list[str]) -> str:
    """The end of the session's transcript; ``""`` when the call names none or it cannot be read (then ``notes`` says
    so): the call's own words still count."""
    if not transcript:
        return ""
    try:
        with open(transcript, "rb") as handle:
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - _TAIL_BYTES))
            return handle.read().decode("utf-8", "replace")
    except OSError as exc:
        notes.append(f"Not checked: the page and the element of the click, the transcript cannot be read ({exc}).")
        return ""


def _label(ref: str, seen: str) -> str:
    """What the last ``find`` or ``read_page`` said of the element ``ref``."""
    if not re.fullmatch(r"\w+", ref):
        return ""
    lines = re.findall(rf"(?:\\n|\")([^\"\\]*(?:\\\"[^\"\\]*)*\b{ref}\b(?:[^\"\\]|\\\")*)", seen)
    return lines[-1][:200] if lines else ""


def _address(step: dict[str, object], seen: str) -> str:
    """The page the tab shows, from the last line the browser tools printed about it."""
    tab = re.sub(r"\D", "", str(step.get("tabId") or ""))
    if not tab:
        return ""
    pages = re.findall(rf"tabId {tab}: .{{0,400}}?\((https?://[^\s)\"\\]+)", seen)
    return pages[-1] if pages else ""


def _on_page(step: dict[str, object], seen: str) -> str:
    page = re.match(r"https?://([^/]+)", _address(step, seen))
    return f" on {page[1]}" if page else ""


def _short(words: str, at: int) -> str:
    return " ".join(words[max(0, at - 30):at + 60].split())
