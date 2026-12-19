"""Rule-preservation checks for the own-pr prompt bodies.

Split out of ``_own_pr_prompt_core.py`` (hstack#1489) and re-exported
from it. The contracts themselves live in
:mod:`_own_pr_prompt_rule_contracts`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from _own_pr_prompt_core import extract_claude_core, extract_codex_prompt_heredoc  # noqa: E402
from _own_pr_prompt_rule_contracts import RULE_CONTRACT, RULE_CONTRACT_CI_FAILED  # noqa: E402


def assert_canonical_rules_in_claude_core(claude_prompt_path: Path) -> list[str]:
    """Return diagnostic strings for any rule in :data:`RULE_CONTRACT`
    whose canonical phrasing is missing from the claude marker region.

    Post-PR-C this is the primary drift gate. The codex agnostic body
    is *derived* from the claude marker region at runtime via
    :func:`translate_claude_to_codex`, so a rule deleted from claude
    is ALSO deleted from the codex body — the contract test fires
    once at the canonical source instead of having to verify both
    copies independently.

    Returns ``[]`` when every contract rule is present.
    """
    claude_core = extract_claude_core(claude_prompt_path)
    diagnostics: list[str] = []
    flags = re.IGNORECASE | re.DOTALL
    for rule_name, pattern in RULE_CONTRACT:
        if not re.search(pattern, claude_core, flags=flags):
            diagnostics.append(
                f"rule {rule_name!r}: pattern {pattern!r} not found in "
                f"claude marker region of "
                f"{claude_prompt_path!s}. Either the rule was deleted "
                f"from the prompt body (restore it between the "
                f"BEGIN/END AGNOSTIC CORE markers — the codex executor "
                f"derives its agnostic body from this region at "
                f"runtime, so the deletion would silently propagate) "
                f"or the canonical phrasing changed (update "
                f"RULE_CONTRACT in scripts/_own_pr_prompt_core.py to "
                f"match)."
            )
    return diagnostics


def assert_rule_parity(claude_prompt_path: Path, codex_legacy_path: Path) -> list[str]:
    """Legacy pre-PR-C drift gate kept for historical reference.

    Pre-PR-C the codex runner embedded a heredoc duplicate of the
    agnostic body that drifted across PRs. This function compared
    keyword presence across both copies and named the missing copy
    when one drifted. After PR C, the codex body is derived from the
    claude marker region at runtime, so cross-executor parity is
    structural (by construction) and the keyword-parity check is
    redundant. The new canonical drift gate is
    :func:`assert_canonical_rules_in_claude_core`.

    Behavior is unchanged for backward compatibility: when invoked
    against the post-PR-C codex runner shape (heredoc only contains
    the codex opener metadata, NOT the agnostic body), most rules
    legitimately appear ONLY in the claude side — that is now the
    expected steady state. Callers should migrate to
    :func:`assert_canonical_rules_in_claude_core` instead.
    """
    claude_core = extract_claude_core(claude_prompt_path)
    codex_heredoc = extract_codex_prompt_heredoc(codex_legacy_path)
    diagnostics: list[str] = []
    flags = re.IGNORECASE | re.DOTALL
    for rule_name, pattern in RULE_CONTRACT:
        in_claude = bool(re.search(pattern, claude_core, flags=flags))
        in_codex = bool(re.search(pattern, codex_heredoc, flags=flags))
        diagnostic = _parity_diagnostic(rule_name, pattern, in_claude=in_claude, in_codex=in_codex)
        if diagnostic is not None:
            diagnostics.append(diagnostic)
    return diagnostics


def _parity_diagnostic(rule_name: str, pattern: str, *, in_claude: bool, in_codex: bool) -> str | None:
    """Return the drift diagnostic for one rule, or ``None`` when both copies agree."""
    if in_claude and not in_codex:
        return (
            f"rule {rule_name!r}: present in claude prompt's "
            f"agnostic core but MISSING from codex prompt heredoc. "
            f"Backport the rule into "
            f"templates/scripts/legacy/codex-own-pr.sh.bak (the "
            f"codex prompt body) and add a regression line to "
            f"the contract test."
        )
    if in_codex and not in_claude:
        return (
            f"rule {rule_name!r}: present in codex prompt heredoc "
            f"but MISSING from claude prompt's agnostic core. "
            f"Backport the rule into "
            f"templates/claude/commands/own-pr.md.j2 (the claude "
            f"prompt body, between the BEGIN/END AGNOSTIC CORE "
            f"markers)."
        )
    if not in_claude and not in_codex:
        return (
            f"rule {rule_name!r}: pattern {pattern!r} not found in "
            f"either prompt body. Either the rule is genuinely "
            f"missing from canonical (write it into both prompts), "
            f"or the regex needs an update because the canonical "
            f"phrasing changed (update RULE_CONTRACT here)."
        )
    return None


def assert_ci_failed_rule_preservation(claude_prompt_path: Path) -> list[str]:
    """Return diagnostic strings for any rule in
    :data:`RULE_CONTRACT_CI_FAILED` whose canonical phrasing is
    missing from the agnostic core of own-pr-ci-failed.md.

    This is the single-source variant of :func:`assert_rule_parity` —
    no codex CI-failed counterpart exists yet, so the contract is
    "rules survive edits to the file" rather than "rules match across
    executors". A new codex sibling would extend this into a parity
    check using the same RULE_CONTRACT_CI_FAILED list.
    """
    core = extract_claude_core(claude_prompt_path, marker_tag="own-pr-ci-failed")
    diagnostics: list[str] = []
    flags = re.IGNORECASE | re.DOTALL
    for rule_name, pattern in RULE_CONTRACT_CI_FAILED:
        if not re.search(pattern, core, flags=flags):
            diagnostics.append(
                f"rule {rule_name!r}: pattern {pattern!r} not found in "
                f"own-pr-ci-failed.md agnostic core. Either the rule was "
                f"deleted from the prompt body (restore it between the "
                f"BEGIN/END AGNOSTIC CORE markers) or the canonical "
                f"phrasing changed (update RULE_CONTRACT_CI_FAILED in "
                f"scripts/_own_pr_prompt_core.py to match)."
            )
    return diagnostics
