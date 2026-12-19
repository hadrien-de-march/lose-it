"""Shape contract for the codex runner's runtime-include block.

Split out of ``_own_pr_prompt_core.py`` (hstack#1489) and re-exported
from it.
"""

from __future__ import annotations

import re
from pathlib import Path

# Each (fragment, message) pair: the fragment must appear verbatim in the
# runner's runtime-include python block, else ``message`` is reported.
_RUNTIME_INCLUDE_FRAGMENTS: tuple[tuple[str, str], ...] = (
    (
        'sys.path.insert(0, os.environ["OWN_PR_SCRIPTS_DIR"])',
        "codex runner runtime-include block does not extend "
        "sys.path from ``OWN_PR_SCRIPTS_DIR`` before importing "
        "the helper."
    ),
    (
        "from _own_pr_prompt_core import (",
        "codex runner runtime-include block does not import the "
        "own-pr prompt helper module in the dedicated python block."
    ),
    (
        "resolve_claude_command_path,",
        "codex runner runtime-include block does not import "
        "``resolve_claude_command_path`` — synced consumer repos "
        "need ``.claude/commands`` while the source repo needs "
        "``templates/claude/commands``."
    ),
    (
        "resolve_claude_command_path(",
        "codex runner runtime-include block does not resolve the "
        "claude prompt via ``resolve_claude_command_path``."
    ),
    (
        'marker_tag="own-pr"',
        "codex runner runtime-include block does not require a valid "
        "``own-pr`` AGNOSTIC CORE marker when resolving the claude "
        "prompt; stale pre-marker prompts would prevent fallback roots "
        "from being tried."
    ),
    (
        "diagnostic_stream=sys.stderr",
        "codex runner runtime-include block does not log which stale "
        "prompt candidate was skipped before a later fallback won; "
        "operators need that stderr trail to diagnose runtime prompt "
        "resolution."
    ),
    (
        'command_name="own-pr.md"',
        "codex runner runtime-include block does not request the "
        "``own-pr.md`` claude command from "
        "``resolve_claude_command_path``."
    ),
    (
        "extract_claude_core(",
        "codex runner runtime-include block does not call "
        "``extract_claude_core``."
    ),
    (
        "translate_claude_to_codex(",
        "codex runner runtime-include block does not call "
        "``translate_claude_to_codex``."
    ),
)

_MISSING_INCLUDE_BLOCK = (
    "codex runner does not append the agnostic body via the "
    "expected ``python3 - <<'PY' >>\"$prompt_file\"`` runtime-"
    "include block. Restore the dedicated python heredoc in "
    "the prompt-emission section; comments alone do not pin "
    "the runner shape."
)
_UNQUOTED_CLOSER = (
    "codex runner still emits its codex-specific closer with "
    "an unquoted heredoc delimiter. Markdown code spans inside "
    "that block execute as command substitution while the "
    "prompt renders; replace the closer emission with a "
    "quoted or non-shell-interpolated form."
)


def assert_codex_runner_uses_runtime_include(codex_legacy_path: Path) -> list[str]:
    """Return diagnostic strings if the codex bash runner does NOT
    use the runtime-include path that PR C introduced.

    Specifically, the runner's agnostic-body emission section MUST:

    * Invoke ``python3`` and append the rendered body to
      ``>>"$prompt_file"``.
    * Import ``extract_claude_core``, ``resolve_claude_command_path``,
      and ``translate_claude_to_codex`` from this module.
    * Resolve the claude prompt via ``resolve_claude_command_path`` so
      both synced-consumer (``.claude/commands``) and source-checkout
      (``templates/claude/commands``) layouts work.

    Without this, a future agent could regress the runner back to a
    heredoc-embedded duplicate and reintroduce the drift PR C
    structurally eliminated. Returns ``[]`` when the include is
    present.
    """
    body = codex_legacy_path.read_text(encoding="utf-8")
    diagnostics: list[str] = []
    match = re.search(
        r'OWN_PR_REPO_ROOT=.*?python3 - <<\'PY\' >>"\$prompt_file"\n(.*?)\nPY\n',
        body,
        flags=re.DOTALL,
    )
    if match is None:
        diagnostics.append(_MISSING_INCLUDE_BLOCK)
        return diagnostics
    py_block = match.group(1)
    for fragment, message in _RUNTIME_INCLUDE_FRAGMENTS:
        if fragment not in py_block:
            diagnostics.append(message)
    if 'cat >>"$prompt_file" <<EOF' in body:
        diagnostics.append(_UNQUOTED_CLOSER)
    return diagnostics
