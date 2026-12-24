"""Keep ONE open issue per repository in step with a dependency audit report.

A blocking hole opens the issue or rewrites its body; it closes once the holes are gone. It never closes on a report
that could not look: neither when the advisories were unreadable, nor while a manifest that held a hole, or the one that
declares the packages of a lock file that held one, is unresolved.
The issue is found by a marker in its body, so a renamed one is still the same issue.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from .report import blocking_upgrades, headline, notes, upgrade_table

LABEL = "dependency-audit"
TITLE = "Dependency audit: known security holes in the declared dependencies"
_MARKER = re.compile(r"<!-- dependency-audit manifests=(\[.*?\]) -->")
#: GitHub refuses a body over 65,536 characters.
MAX_BODY = 60_000
#: Files that state the same packages when they share a folder: one is unresolved, so what another held is unknown.
_FAMILIES = (frozenset({"package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml"}),
             frozenset({"pyproject.toml", "uv.lock", "poetry.lock", "setup.py"}))
_SECONDS = 120

#: ``(gh arguments, JSON input or None)`` to what gh printed; tests pass a stub.
Gh = Callable[[list[str], "dict[str, object] | None"], str]


class GhError(Exception):
    """A gh call failed; the message quotes it."""


def run_gh(args: list[str], data: dict[str, object] | None) -> str:
    """One gh call; JSON input goes through stdin, so a long body never meets the argument limit."""
    text = json.dumps(data) if data is not None else None
    try:
        done = subprocess.run(["gh", *args], input=text, capture_output=True, text=True, timeout=_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GhError(f"gh {' '.join(args[:4])}: {exc}") from exc
    if done.returncode != 0:
        raise GhError(f"gh {' '.join(args[:4])}: exit {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def open_issues(repo: str, gh: Gh) -> dict[int, str]:
    """The open issues of this check, oldest first: number to body."""
    listed = gh(["api", f"repos/{repo}/issues?state=open&labels={LABEL}&per_page=100", "--paginate", "--jq",
                 ".[] | select(.pull_request | not) | {number, body}"], None)
    rows = [json.loads(line) for line in listed.splitlines() if line.strip()]
    return {int(row["number"]): str(row["body"]) for row in sorted(rows, key=lambda row: int(row["number"]))
            if _MARKER.search(str(row["body"] or ""))}


def body(report: dict[str, object], retained: frozenset[str] = frozenset()) -> str:
    """The issue's text; the same holes give the same text, so an unchanged day edits nothing.

    ``retained`` are manifests that held a hole earlier and are still unresolved: the marker keeps them.
    """
    rows = blocking_upgrades(report)
    held = retained | {str(row["manifest"]) for row in rows}
    marker = f"<!-- dependency-audit manifests={json.dumps(sorted(held))} -->"
    head = [marker, headline(report),
            "One line per package, with the highest of the versions that fix its holes at or over the threshold. The "
            "daily check rewrites this text and closes the issue when they are gone. To tolerate one for a while, add "
            "it to `dependency_audit.accepted` in `.hstack.yaml` with a reason and an end date."]
    tail = [*notes(report), "Every hole with its advisory: `python3 scripts/dependency_audit --ref origin/main`"]
    shown = len(rows)
    while True:
        cut = [f"{len(rows) - shown} more packages are not shown."] if shown < len(rows) else []
        text = "\n\n".join([*head, upgrade_table(rows[:shown]), *cut, *tail]) + "\n"
        if len(text) <= MAX_BODY or not shown:
            return text[:MAX_BODY]
        shown = shown * 3 // 4


def _still_unknown(old_body: str, report: dict[str, object]) -> list[str]:
    """The manifests that held a hole in the open issue and could not be resolved this time."""
    match = _MARKER.search(old_body)
    held = set(json.loads(match.group(1))) if match else set()
    unresolved = {str(one["manifest"]) for one in report["unresolved"]}
    return sorted(path for path in held if unresolved & _same_packages(path))


def _same_packages(manifest: str) -> set[str]:
    """``manifest`` and the files beside it that state the same packages."""
    folder, slash, name = manifest.rpartition("/")
    family = next((names for names in _FAMILIES if name in names), frozenset({name}))
    return {f"{folder}{slash}{one}" for one in family}


def _close(repo: str, number: int, why: str, gh: Gh) -> str:
    gh(["api", f"repos/{repo}/issues/{number}/comments", "--input", "-"], {"body": why})
    gh(["api", "-X", "PATCH", f"repos/{repo}/issues/{number}", "--input", "-"],
       {"state": "closed", "state_reason": "completed"})
    return f"closed #{number}: {why}"


def update(repo: str, report: dict[str, object], gh: Gh = run_gh) -> list[str]:
    """Bring the issue in step with ``report``; what was done, one line each."""
    if report["unreadable"]:
        raise GhError("the report could not read the advisories, so it says nothing about the holes")
    existing = open_issues(repo, gh)
    if not blocking_upgrades(report):
        return [_settle(repo, number, old, report, gh) for number, old in existing.items()] or ["no hole, no issue"]
    text = body(report, frozenset(path for old in existing.values() for path in _still_unknown(old, report)))
    if not existing:
        gh(["label", "create", LABEL, "--repo", repo, "--force", "--color", "B60205", "--description",
            "Known security holes in the declared dependencies"], None)
        answer = gh(["api", f"repos/{repo}/issues", "--input", "-"], {"title": TITLE, "body": text, "labels": [LABEL]})
        return [f"opened #{json.loads(answer)['number']}"]
    (first, old), *extra = existing.items()
    done = [f"#{first} is up to date"]
    if old.replace("\r\n", "\n").strip() != text.strip():
        gh(["api", "-X", "PATCH", f"repos/{repo}/issues/{first}", "--input", "-"], {"body": text})
        done = [f"updated #{first}"]
    return done + [_close(repo, number, f"#{first} already tracks these holes.", gh) for number, _ in extra]


def _settle(repo: str, number: int, old: str, report: dict[str, object], gh: Gh) -> str:
    unknown = _still_unknown(old, report)
    if unknown:
        return f"#{number} stays open: {', '.join(unknown)} held a hole and could not be resolved this time"
    return _close(repo, number, f"No hole at or over `{report['fail_on']}` is left on the default branch.", gh)


def main(argv: list[str]) -> int:
    """The ``issue`` verb."""
    parser = argparse.ArgumentParser(prog="dependency_audit issue", description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--report", type=Path, required=True, help="the file --json wrote")
    args = parser.parse_args(argv)
    try:
        done = update(args.repo, json.loads(args.report.read_text(encoding="utf-8")))
    except (GhError, OSError, ValueError) as exc:
        print(f"dependency-audit issue: {exc}", file=sys.stderr)
        return 2
    print("\n".join(f"dependency-audit issue: {line}" for line in done))
    return 0
