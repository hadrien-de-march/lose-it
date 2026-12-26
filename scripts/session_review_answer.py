"""What a reviewer answered, also in a run that no verdict ever took in (docs/session-review.md).

The commands and the review job both load it. Python 3.8 and the standard library only.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence

from session_review_brief import Earlier
from session_review_extract import parse_final

SEVERE = ("HIGH", "DESIGN_CONFLICT")
BLOCKING = (*SEVERE, "MEDIUM")
#: The states an earlier finding has in the end; only the first closes it.
RESOLVED, UNRESOLVED = "resolved", "unresolved"
#: Opens the description of an earlier finding that is not repaired.
STILL_OPEN = "Still open from an earlier review: "


def answered(answer: Mapping[str, object], key: str) -> list[Mapping[str, object]]:
    """The objects of one list of an answer."""
    value = answer.get(key)
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def grade_of(answer: Mapping[str, object], finding: Earlier) -> tuple[str, str]:
    """The state of an earlier finding and its evidence: resolved only when graded once, so, and with a citation."""
    found = [item for item in answered(answer, "earlier") if str(item.get("id")) == finding.id]
    cited = found[0].get("citation") if len(found) == 1 else None
    citation = cited.strip() if isinstance(cited, str) else ""
    closed = bool(citation) and str(found[0].get("state")).strip().lower() == RESOLVED
    return RESOLVED if closed else UNRESOLVED, citation


def review_findings(answer: Mapping[str, object]) -> list[Mapping[str, object]]:
    """The findings of an answer."""
    review = answer.get("review")
    return answered(review, "findings") if isinstance(review, Mapping) else []


def _spelled(path: object, changed: Collection[str]) -> str | None:
    """The changed file that *path* names: exactly, or with folders of the reviewer's machine before it."""
    text = str(path or "")
    return max((name for name in changed if text == name or text.endswith(f"/{name}")), key=len, default=None)


def _placed(finding: Mapping[str, object], changed: Mapping[str, int]) -> dict[str, object]:
    path = str(finding.get("path") or "")
    known = _spelled(path, changed)
    if known or (path and str(finding.get("severity") or "").upper() not in ("MEDIUM", "LOW")):
        return {**finding, "path": known or path}
    whole = next((name for name, lines in changed.items() if lines), next(iter(changed), None))
    return {**finding, "path": whole, "line": None,
            "problem": f"(On {path or 'the change as a whole'}.) {finding.get('problem') or ''}".strip()}


def placed(answer: Mapping[str, object], changed: Mapping[str, int]) -> dict[str, object]:
    """*answer* with every path read as one of the *changed* files, given with their lines at the head.

    A finding about something else, such as the pull request's text, stands at the first of them and says what it is on.
    Refused for its citation, a whole review would be lost; shown without a file, the next brief could not read it
    back, and no session could ever close it. A HIGH on a file outside the change is left to check 11.
    """
    out, covered, review = dict(answer), answer.get("coverage"), answer.get("review")
    if isinstance(covered, list):
        out["coverage"] = [{**item, "path": _spelled(item.get("path"), changed) or item.get("path")}
                           if isinstance(item, Mapping) else item for item in covered]
    found = review.get("findings") if isinstance(review, Mapping) else None
    if isinstance(review, Mapping) and isinstance(found, list):
        out["review"] = {**review, "findings": [
            _placed(item, changed) if isinstance(item, Mapping) else item for item in found]}
    return out


def _is_answer(value: object) -> bool:
    review = value.get("review") if isinstance(value, Mapping) else None
    return isinstance(review, Mapping) and isinstance(review.get("findings"), list)


def opinion_in(final_text: str) -> dict[str, object] | None:
    """What a reviewer found, also when it wrote words around its answer: the last object that holds findings.

    For the findings only: check 13 still refuses a text that is not the bare answer. None when nothing can be read.
    """
    bare = parse_final(final_text)
    if _is_answer(bare):
        return bare
    decoder, found, at = json.JSONDecoder(), None, final_text.find("{")
    while at >= 0:
        try:
            value, end = decoder.raw_decode(final_text, at)
        except ValueError:  # why: no JSON object starts at this brace; the next one is tried
            end = at + 1
        else:
            found = value if _is_answer(value) else found
        at = final_text.find("{", end)
    return found


def final_text_of(evidence: str) -> str:
    """The reviewer's last text in the message of an evidence tag; the message itself when that is no evidence."""
    try:
        read = json.loads(evidence)
    except ValueError:  # why: a tag that holds no JSON is read as the answer itself
        return evidence
    return str(read.get("final_text") or "") if isinstance(read, dict) else evidence


def _described(finding: Mapping[str, object]) -> str:
    parts = [str(finding.get(key) or "").strip() for key in ("title", "problem")]
    tail = [f"{label}: {str(finding.get(key)).strip()}" for key, label in (("fix", "Fix"), ("guard_test", "Guard test"))
            if finding.get(key)]
    return " ".join(part for part in (*parts, *tail) if part)


def _as_finding(finding: Mapping[str, object]) -> dict[str, object]:
    line = finding.get("line")
    fix = str(finding.get("fix") or "").strip()
    level = str(finding.get("severity") or "").upper()
    return {"severity": level if level in (*BLOCKING, "LOW") else "HIGH", "file": finding.get("path") or None,
            "line": line if isinstance(line, int) and line > 0 else None, "description": _described(finding),
            "fix_proposal": {"prompt": fix, "snippet": None, "options": None, "proposal_confidence": "medium"}
            if fix else None}


def as_verdict(answer: Mapping[str, object], earlier: Sequence[Earlier],
               held: Collection[str] = ()) -> dict[str, object]:
    """The reviewer's answer as the review script's verdict: an earlier finding not resolved still blocks.

    One whose id is in *held* blocks whatever its grade. A severity outside the four known ones is read as HIGH, never
    dropped.
    """
    findings = [_as_finding(item) for item in review_findings(answer)]
    for item in earlier:
        if item.id in held or grade_of(answer, item)[0] != RESOLVED:
            findings.append({"severity": item.severity, "file": item.path or None, "line": item.line or None,
                             "description": STILL_OPEN + item.text, "fix_proposal": None})
    fails = any(item["severity"] in BLOCKING for item in findings)
    return {"verdict": "FAIL" if fails else "PASS", "findings": findings}
