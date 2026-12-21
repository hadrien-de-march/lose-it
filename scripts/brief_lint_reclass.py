"""The refusal messages of ``scripts/brief_lint.py`` that tell a session to change class, complete in one retry.

A refused Agent launch throws away the whole generated brief, and a refusal that names only part of the fix costs a
second refusal (2026-12-20: a critical brief told to re-class as investigation or mechanical was refused again for its
missing ``Runbook:`` line, which the first refusal never named). So every message that suggests another class names
ALL the lines that class requires, each with an example value, the ``Changes:`` line to set, and the
``Tier override:`` line the launch gate needs above the class ceiling: applying exactly the lines it names yields a
brief that passes. A ``Changes:`` value outside its grammar names the allowed values.

Loaded by ``brief_lint.py`` through ``load_sibling`` (the hook runs ``python3 -I``).
"""

from __future__ import annotations

#: The lines a brief re-classed to each non-critical class must carry, with an example value.
CLASS_LINES = {
    "investigation": ("Task class: investigation", "Scope: <the one question or PR this run answers>"),
    "mechanical": ("Task class: mechanical", "Runbook: <the exact commands, in order, with the line each prints>"),
}
#: The ceiling of each class in the launch gate (``agent_effort_gate.py``); above it the launch needs ``TIER``.
CEILINGS = {"investigation": "sonnet at medium effort", "mechanical": "haiku at low effort"}
TIER = "Tier override: <why it needs a stronger model or effort>"
NO_DIFF = "Changes: none"
CHANGES_VALUES = (
    "allowed values: `code` (a reviewed code PR, the only critical work), `docs` (a docs or ledger PR) or `none` "
    "(no diff: a merge, rebase, re-stamp, census or ops run, which is investigation or mechanical work), each "
    "optionally followed by `: <note>`"
)


def advice_lines(klass: str, changes: str = NO_DIFF) -> list[str]:
    """Every line a brief re-classed to ``klass`` sets, in order: its class lines, its ``Changes:`` line, the tier."""
    return [*CLASS_LINES[klass], changes, TIER]


def reclass(classes: tuple[str, ...], changes: str = NO_DIFF) -> str:
    """The advice naming, for each class offered, every line that class needs."""
    options = [
        "`" + "` + `".join(advice_lines(klass, changes)[:3]) + "`" + f", and `{TIER}` above {CEILINGS[klass]}"
        for klass in classes
    ]
    return (
        "re-class it, setting exactly these lines: " + "; or ".join(options)
        + " (each replaces the line of the same key; a re-classed brief needs no `Owns PR:` or `Failure modes:`)"
    )


#: A critical brief declaring a non-code diff, and the re-class each one takes.
NOT_CRITICAL_CHANGES = {
    "docs": "a docs or ledger PR: " + reclass(("investigation",), "Changes: docs"),
    "none": "no diff (merge, rebase, re-stamp, census): " + reclass(("mechanical", "investigation")),
}


def no_pr_defect(said: str) -> str:
    """A critical brief that owns no PR or scopes itself read-only; ``said`` names the line that says so."""
    return f"a critical brief with {said} owns no reviewed code PR: " + reclass(("investigation", "mechanical"))


def changes_defect(kind: str) -> str:
    """A critical brief whose ``Changes:`` declares no code diff (``docs`` or ``none``)."""
    return f"a critical brief with `Changes: {kind}` is {NOT_CRITICAL_CHANGES[kind]}"


def retry_hint(keys: list[str]) -> str:
    """What a refusal after a repair adds: the hook repairs those lines itself, so only the listed lines change."""
    named = ", ".join(f"`{key}:`" for key in keys)
    where = (
        "; it repairs `Changes:` only in a critical brief, so a re-classed brief sets the `Changes:` line named above"
        if "Changes" in keys else ""
    )
    return f"(The hook repaired {named} by itself{where}. Fix only the lines listed.)"
