"""Walk production trees for ``resolve_claude_command_path`` callers.

Split out of ``_own_pr_prompt_core.py`` (hstack#1489) and re-exported
from it. Each call site is judged by
:func:`_own_pr_prompt_marker_tag._resolve_calls_missing_marker_tag`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from _own_pr_prompt_marker_tag import _resolve_calls_missing_marker_tag  # noqa: E402

_PY_HEREDOC_PATTERN: re.Pattern[str] = re.compile(
    # ``<<'TAG'`` may be followed by shell redirections / pipes /
    # other tokens on the same line before the newline that opens the
    # body (canonical codex runner uses ``<<'PY' >"$prompt_file"``).
    # The closing tag must appear on its own line; ``(?P=tag)\s*$`` in
    # MULTILINE mode pins that.
    r"<<'(?P<tag>PY|PYTHON)'[^\n]*\n(?P<body>.*?)\n(?P=tag)\s*$",
    flags=re.DOTALL | re.MULTILINE,
)

_OUTSIDE_HEREDOC_REASON = (
    "resolve_claude_command_path "
    "appears in a shell file outside a recognised "
    "``<<'PY' ... PY`` Python heredoc and outside a "
    "shell comment — the contract cannot ast-verify "
    "the call. Wrap the call in a "
    "``python3 - <<'PY'``-style heredoc (matching the "
    "canonical codex runner shape at "
    "templates/scripts/legacy/codex-own-pr.sh.bak), "
    "or extend "
    "assert_production_resolve_callers_pass_marker_tag "
    "to recognise the new shape."
)


def assert_production_resolve_callers_pass_marker_tag(
    roots: tuple[Path | str, ...],
) -> list[str]:
    """Pin ``marker_tag=`` on every production call to
    ``resolve_claude_command_path``.

    Without this contract, a future caller that omits ``marker_tag``
    would silently re-introduce the failure mode hstack#548 surfaced —
    a stale ``.claude/commands/own-pr.md`` (lacking ``BEGIN AGNOSTIC
    CORE`` markers) would be accepted as a valid candidate, and the
    runner-checkout fallback that hstack#553 calls out as the safety
    net would never fire because resolution would stop at the first
    existing path. Forcing every production caller through
    ``marker_tag`` makes the marker-validation fallback the canonical
    pattern for ALL canonical-prompt reads.

    Implementation: parse Python files via :mod:`ast` and inspect each
    ``ast.Call`` node whose func name is ``resolve_claude_command_path``;
    require ``marker_tag`` in the call's keyword arguments. For shell
    files (``.sh`` / ``.bak``) extract every ``<<'PY' ... PY`` heredoc
    body and parse THAT as Python — the canonical codex runner wraps
    the call in such a heredoc. A substring check on the raw source
    would silently pass when ``marker_tag`` appears in a comment or
    string literal without being a real kwarg (hstack#554 review
    MEDIUM); the AST parse closes that gap.

    The check walks ``roots`` (typically the repo's ``templates/``,
    ``scripts/``, and ``src/hstack/resources/templates/`` trees), skips
    test files and the helper module itself (which defines the
    function and is allowed to reference it without invoking it).

    Returns ``[]`` when the contract holds.
    """
    diagnostics: list[str] = []
    for raw_root in roots:
        root = Path(raw_root)
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if _is_scanned_file(path):
                diagnostics.extend(_file_diagnostics(path))
    return diagnostics


def _is_scanned_file(path: Path) -> bool:
    """True for a production ``.py`` / ``.sh`` / ``.bak`` file the contract covers."""
    if not path.is_file():
        return False
    if path.suffix not in (".py", ".sh", ".bak"):
        return False
    # Skip tests and the helper module that DEFINES the function.
    # The helper module references the function name in
    # docstrings and signatures, never invokes it.
    if path.name == "_own_pr_prompt_core.py":
        return False
    return not (path.name.startswith("test_") or "/tests/" in str(path))


def _file_diagnostics(path: Path) -> list[str]:
    """Return the contract diagnostics for one scanned file."""
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [
            f"{path!s}: could not read for resolve_claude_command_path "
            f"contract check (cause: {exc!r})"
        ]
    if "resolve_claude_command_path" not in content:
        return []
    if path.suffix == ".py":
        return [f"{path!s}:{line_no}: {reason}" for line_no, reason in _resolve_calls_missing_marker_tag(content)]
    return _shell_file_diagnostics(path, content)


def _shell_file_diagnostics(path: Path, content: str) -> list[str]:
    """Check every Python heredoc in a shell file, then any call outside them.

    Extract Python heredocs, parse each, AND track heredoc spans so we
    can flag ANY ``resolve_claude_command_path`` occurrence that falls
    OUTSIDE every heredoc (#555 review MEDIUM-2: a shell file with a
    recognised heredoc could still contain a separate call in raw shell
    text and the previous "if heredoc_count == 0" gate would silently
    accept it).
    """
    diagnostics: list[str] = []
    heredoc_spans: list[tuple[int, int]] = []
    for hd in _PY_HEREDOC_PATTERN.finditer(content):
        heredoc_spans.append((hd.start(), hd.end()))
        body = hd.group("body")
        # Heredoc body starts on the line AFTER ``<<'PY'``;
        # ast.lineno is 1-based, so offset = heredoc_start_line
        # aligns body line 1 with file line heredoc_start_line+1.
        heredoc_start_line = content.count("\n", 0, hd.start()) + 1
        line_offset = heredoc_start_line
        for body_line, reason in _resolve_calls_missing_marker_tag(body, line_offset=line_offset):
            diagnostics.append(f"{path!s}:{body_line}: {reason}")
    diagnostics.extend(_outside_heredoc_diagnostics(path, content, heredoc_spans))
    return diagnostics


def _outside_heredoc_diagnostics(path: Path, content: str, heredoc_spans: list[tuple[int, int]]) -> list[str]:
    """Flag resolver occurrences outside every heredoc and every shell comment.

    If an occurrence isn't enclosed by ANY heredoc span, the contract
    cannot ast-verify it — flag the file as unverifiable. Shell comment
    lines (``^\\s*#``) are excluded so a docstring/comment that mentions
    the function name as documentation does not trigger the diagnostic;
    a future actual call in raw shell text would not be on a comment
    line and would still trigger.
    """
    content_lines = content.splitlines(keepends=True)
    line_starts: list[int] = [0]
    for ln in content_lines[:-1] if content_lines else []:
        line_starts.append(line_starts[-1] + len(ln))
    diagnostics: list[str] = []
    for occ in re.finditer(r"\bresolve_claude_command_path\b", content):
        pos = occ.start()
        if any(span_start <= pos < span_end for span_start, span_end in heredoc_spans):
            continue
        # Comment lines (leading whitespace + ``#``) don't execute, so
        # they cannot actually call the function.
        line_idx = _line_index(line_starts, pos)
        line_text = content_lines[line_idx] if content_lines else ""
        if re.match(r"^\s*#", line_text):
            continue
        diagnostics.append(f"{path!s}:{line_idx + 1}: {_OUTSIDE_HEREDOC_REASON}")
    return diagnostics


def _line_index(line_starts: list[int], pos: int) -> int:
    """Binary search the index of the line containing offset ``pos``."""
    lo, hi = 0, len(line_starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if line_starts[mid] <= pos:
            lo = mid
        else:
            hi = mid - 1
    return lo
