#!/usr/bin/env python3
"""The GitHub labels the alerting channels write, DECLARED so they can be made.

Ported from the fleet's reference consumer (its ``scripts/ci_alert_labels.py``). A label is REPOSITORY state, not
repository content: nothing in the tree mentioned it, so no test could see it was absent. The reference consumer
shipped a watchdog carrying ``LABEL = "main-verdict"`` that never created the label; ``gh issue create --label
main-verdict`` then failed with ``could not add label: 'main-verdict' not found`` and the watchdog filed nothing on
every tick it ever ran, so a red ``main`` went unreported by the mechanism built to report it.

The declaration lives here instead, and three things hang off it:

1. :func:`spec_for` refuses an UNDECLARED label loudly, naming it: a channel cannot invent a label nothing provisions;
2. a channel provisions its label at RUN time from the declaration (:func:`label_create_argv`, :func:`ensure_label`),
   so a fresh clone, a restored repository or a label a human deleted heals on the next tick;
3. ``tests/test_ci_alert_labels.py`` asserts every canonical channel's label is declared here and every declaration
   has a channel, in both directions.

:data:`CANONICAL_ALERT_LABELS` holds the labels of hstack's own channels. A consumer declares the labels of ITS
channels in ``.hstack.yaml`` (``ci_alert_labels:``, a mapping of label to ``color`` and ``description``); sync renders
them into ``ci_alert_labels_declared.json`` beside this file, which :func:`load_declared` reads. An importer sees
both together: ``ALERT_LABELS`` (:func:`alert_labels`) and ``spec_for(label)``.

Usage:
  ci_alert_labels.py ensure --repo OWNER/NAME LABEL [LABEL ...] [--declared FILE]
  ci_alert_labels.py list [--declared FILE]

Exit codes: 0 ok; 1 a ``gh label create`` failed (named); 2 an undeclared label or an unreadable declared file.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

#: The rendered consumer declarations, beside this file (``.hstack.yaml`` ``ci_alert_labels:``).
DECLARED_FILE = Path(__file__).resolve().parent / "ci_alert_labels_declared.json"
#: GitHub refuses a label name longer than 50 characters and a description longer than 100.
MAX_NAME_CHARS = 50
MAX_DESCRIPTION_CHARS = 100
_NAME_RE = re.compile(r"[^\s,]+")
_COLOR_RE = re.compile(r"[0-9A-Fa-f]{6}")

GhRun = Callable[[list[str]], subprocess.CompletedProcess[str]]


class AlertLabelError(Exception):
    """An undeclared label or an unreadable declaration; the message names it."""


@dataclass(frozen=True)
class LabelSpec:
    """A label's colour and description, as ``gh label create`` wants them.

    ``color`` is six hex digits WITHOUT a leading ``#``: the API stores and returns that spelling.
    """

    color: str
    description: str


CANONICAL_ALERT_LABELS: dict[str, LabelSpec] = {
    "pytest-freshness": LabelSpec(color="B60205", description="main pytest freshness alarm"),
    "platform-cost": LabelSpec(color="FBCA04", description="Weekly hstack platform-cost findings"),
    "phase-6-escalation": LabelSpec(
        color="D93F0B", description="Daemon self-fix escalation log for one Phase 6 failure pattern",
    ),
    "reviewer-auth": LabelSpec(color="B60205", description="A reviewer rung login was refused on a runner"),
}
"""Every label a canonical hstack channel writes through this declaration.

``pytest-freshness``: ``scripts/pytest_freshness_watchdog.py``; ``platform-cost``: ``hstack.platform_cost_weekly``;
``phase-6-escalation``: ``hstack.daemon_self_fix._escalation``; ``reviewer-auth``:
``review_rung_auth_alert.py``. Deliberately not a census of every label a repository
uses: the deferral, hold and review labels have their own provisioning next to their own gates.
"""


def spec_problem(name: object, color: object, description: object) -> str | None:
    """Why ``(name, color, description)`` cannot be provisioned on GitHub, or ``None`` when it can."""
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name) or len(name) > MAX_NAME_CHARS:
        return f"label name {name!r} must be 1-{MAX_NAME_CHARS} characters with no whitespace or comma"
    if not isinstance(color, str) or not _COLOR_RE.fullmatch(color):
        return f"label {name!r}: color {color!r} must be a string of six hex digits, no leading # (quote it in YAML)"
    if not isinstance(description, str) or not description.strip():
        return f"label {name!r}: description must be a non-empty string; got {description!r}"
    if len(description) > MAX_DESCRIPTION_CHARS:
        return f"label {name!r}: description has {len(description)} characters; GitHub allows {MAX_DESCRIPTION_CHARS}"
    return None


def parse_declared(document: object, source: str) -> dict[str, LabelSpec]:
    """The consumer declarations of ``document``; refuses a malformed entry or a redefined canonical label."""
    if not isinstance(document, dict):
        raise AlertLabelError(f"{source}: expected a JSON object of label -> {{color, description}}; got {document!r}")
    declared: dict[str, LabelSpec] = {}
    for name, entry in document.items():
        if not isinstance(entry, dict) or set(entry) != {"color", "description"}:
            raise AlertLabelError(f"{source}: label {name!r} must carry exactly `color` and `description`")
        problem = spec_problem(name, entry["color"], entry["description"])
        if problem is not None:
            raise AlertLabelError(f"{source}: {problem}")
        if name in CANONICAL_ALERT_LABELS:
            raise AlertLabelError(f"{source}: label {name!r} is canonical (CANONICAL_ALERT_LABELS); never redeclare it")
        declared[name] = LabelSpec(color=entry["color"], description=entry["description"])
    return declared


def load_declared(path: Path = DECLARED_FILE) -> dict[str, LabelSpec]:
    """Read the rendered consumer declarations at ``path``; a missing or unreadable file is refused by name."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AlertLabelError(f"{path}: cannot read the declared alert labels ({exc}); run `hstack sync`") from exc
    try:
        document: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AlertLabelError(f"{path}: not JSON ({exc})") from exc
    return parse_declared(document, str(path))


def alert_labels() -> dict[str, LabelSpec]:
    """The canonical labels plus those ``.hstack.yaml`` declares: what ``ALERT_LABELS`` answers.

    A checkout without the rendered file (hstack itself) has the canonical labels only, and stderr says so. A file
    that is there but cannot be read is refused by name.
    """
    if not DECLARED_FILE.exists():
        print(f"ci_alert_labels: {DECLARED_FILE} is absent, so only the canonical labels are known; `hstack sync` "
              "renders it", file=sys.stderr)
        return dict(CANONICAL_ALERT_LABELS)
    return {**CANONICAL_ALERT_LABELS, **load_declared()}


def __getattr__(name: str) -> dict[str, LabelSpec]:
    """``ALERT_LABELS``, read when asked for: a broken declaration must not stop a channel at its import."""
    if name == "ALERT_LABELS":
        return alert_labels()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def spec_for(label: str, declared: Mapping[str, LabelSpec] | None = None) -> LabelSpec:
    """The declared spec for ``label``, or a loud refusal naming it (never a default colour).

    Without ``declared``, a label that is not canonical is looked up in :func:`alert_labels`.
    """
    known = {**CANONICAL_ALERT_LABELS, **(declared or {})}
    if declared is None and label not in known:
        known = alert_labels()
    if label in known:
        return known[label]
    names = ", ".join(sorted(known)) or "(none)"
    raise AlertLabelError(
        f"alert label {label!r} is not declared (CANONICAL_ALERT_LABELS in scripts/ci_alert_labels.py, or "
        f"`ci_alert_labels:` in .hstack.yaml), so nothing provisions it on the repository and "
        f"'gh issue create --label {label}' fails with \"could not add label: '{label}' not found\" "
        f"(known: {names}).",
    )


def label_create_argv(label: str, repo: str | None, declared: Mapping[str, LabelSpec] | None = None) -> list[str]:
    """The ``gh`` argv (without ``gh``) that creates ``label`` on ``repo``, or brings it back to its declaration.

    ``repo=None`` omits ``--repo``, for a caller whose every other ``gh`` call targets the checkout's repository too.
    """
    spec = spec_for(label, declared)
    target = [] if repo is None else ["--repo", repo]
    return ["label", "create", label, *target, "--force", "--color", spec.color, "--description", spec.description]


def ensure_label(*, repo: str | None, label: str, run: GhRun,
                 declared: Mapping[str, LabelSpec] | None = None) -> str | None:
    """Provision ``label`` on ``repo``; ``None`` when it now exists, else the failure, for the caller to report."""
    result = run(label_create_argv(label, repo, declared))
    if result.returncode == 0:
        return None
    where = "the current repository" if repo is None else repo
    return f"gh label create {label} on {where} exited {result.returncode}: {(result.stderr or result.stdout).strip()}"


def _gh(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["gh", *argv], capture_output=True, text=True, check=False, timeout=60)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Provision the declared alert labels of a repository.")
    declared_help = "rendered consumer declarations"
    parser.add_argument("--declared", type=Path, default=DECLARED_FILE, help=declared_help)
    verbs = parser.add_subparsers(dest="verb", required=True)
    # The usage lines put --declared after the verb; SUPPRESS keeps a value given before the verb.
    ensure = verbs.add_parser("ensure", help="create or reset each named label from its declaration")
    ensure.add_argument("--declared", type=Path, default=argparse.SUPPRESS, help=declared_help)
    ensure.add_argument("--repo", required=True, help="owner/name")
    ensure.add_argument("labels", nargs="+")
    listing = verbs.add_parser("list", help="print every declared label as JSON")
    listing.add_argument("--declared", type=Path, default=argparse.SUPPRESS, help=declared_help)
    return parser


def main(argv: list[str] | None = None, run: GhRun = _gh) -> int:
    args = _parser().parse_args(argv)
    try:
        declared = load_declared(args.declared)
        if args.verb == "list":
            known = {**CANONICAL_ALERT_LABELS, **declared}
            listing = {name: {"color": spec.color, "description": spec.description} for name, spec in known.items()}
            print(json.dumps(listing, indent=2, sort_keys=True))
            return 0
        for label in args.labels:  # every label is checked before the first one is created
            spec_for(label, declared)
    except AlertLabelError as exc:
        print(f"ci_alert_labels: {exc}", file=sys.stderr)
        return 2
    failures = [failure for label in args.labels
                if (failure := ensure_label(repo=args.repo, label=label, run=run, declared=declared)) is not None]
    for failure in failures:
        print(f"ci_alert_labels: {failure}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
