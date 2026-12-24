# Source part of ``_daemon_orchestrate_defer``: the merge-hold signal, the publisher footer and the per-mode
# spec type.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


_DO_NOT_MERGE_HELD_RC = 9
_DO_NOT_MERGE_HELD_SIGNAL = "held=do-not-merge"

OrchestrationMode = Literal["high-ultramerge", "medium-only", "mixed-ultramerge"]
FALLBACK_FINDINGS_TEXT = (
    "(verdict text not available; see parent PR's latest agent-review comment)"
)

# Publisher prose appended after the canonical severity sections (blank-line
# separated). Stripped before section extraction so the trailing footer cannot
# be absorbed into the last section's block. Kept as the canonical definition in
# this shared producer module; the watchdog imports it.
_CANONICAL_REVIEW_FOOTER_PHRASES = (
    r"Reviewer infrastructure failed before a valid review verdict was produced\.",
    r"\*\*One or more DESIGN_CONFLICT findings require a user decision",
    r"Per CLAUDE\.md, every HIGH(?: and MEDIUM)? finding must be addressed before merge\.",  # or a consumer script's
    r"Deterministic canonical-sync PASS:",
    r"Reviewer returned PASS with no blocking findings\.",
)
_CANONICAL_REVIEW_FOOTER_ALTERNATION = "|".join(_CANONICAL_REVIEW_FOOTER_PHRASES)
_CANONICAL_REVIEW_FOOTER_RE = re.compile(
    rf"(?m)\n{{2,}}(?=(?:{_CANONICAL_REVIEW_FOOTER_ALTERNATION}))"
)


def _without_canonical_review_footer(verdict_body: str) -> str:
    """Remove only the known publisher prose after canonical sections."""
    footer = _CANONICAL_REVIEW_FOOTER_RE.search(verdict_body)
    return verdict_body[: footer.start()] if footer is not None else verdict_body


@dataclass(frozen=True)
class _ModeSpec:
    severity_lc: str
    severity_uc: str
    # Canonical defer-comment first-line prefix in the ISSUE form, e.g.
    # ``MEDIUMs deferred to issue #``. ``pr-finish-deferred-merge.sh`` and
    # ``guarded-gh-pr-merge.sh`` recognize this (and the legacy PR form
    # below) — keep all three in lock-step.
    defer_first_line_prefix: str
    # Legacy PR-form prefix (``MEDIUMs deferred to #``), retained ONLY so
    # the existing-defer guards still recognize an in-flight PR-form defer
    # posted before this change. Producers no longer EMIT this form.
    legacy_pr_defer_first_line_prefix: str
    # Canonical tracking-issue title prefix, e.g.
    # ``Deferred MEDIUM findings from #``. The (parent, severity) title is
    # the idempotency key for create-or-reuse — never the branch name or
    # head SHA. Mirrors the spirit of the old follow-up title idempotency.
    issue_title_prefix: str
    # Sections of the verdict to include verbatim in the tracking-issue body
    # + defer-comment findings block. ``high-ultramerge`` includes only
    # HIGH; ``medium-only`` includes MEDIUM and LOW; ``mixed-ultramerge``
    # includes HIGH + MEDIUM + LOW so a parent carrying both HIGH and
    # MEDIUM findings doesn't silently drop the MEDIUMs at merge time.
    verdict_sections: tuple[str, ...]
