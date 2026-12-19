"""AST check that ``resolve_claude_command_path`` calls pass ``marker_tag``.

Split out of ``_own_pr_prompt_core.py`` (hstack#1489) and re-exported
from it. :mod:`_own_pr_prompt_marker_scan` walks the production trees
and feeds each Python source (or shell ``<<'PY'`` heredoc body) here.
"""

from __future__ import annotations

import ast

_RESOLVE_NAME = "resolve_claude_command_path"

# The resolver only validates when ``marker_tag`` is a real, non-empty
# value. The contract therefore accepts ONLY a verifiable non-empty
# string literal. ``None`` / ``""`` defeat validation directly; a
# non-literal expression could evaluate to those same values at runtime
# and is therefore unverifiable.
_MARKER_TAG_NONE_REASON = (
    "resolve_claude_command_path call passes "
    "``marker_tag=None`` — the resolver only "
    "validates under ``if marker_tag is not "
    "None:``, so an explicit ``None`` defeats "
    "the contract just as silently as omitting "
    "the kwarg. Pass a real tag value (e.g. "
    "``marker_tag=\"own-pr\"`` or "
    "``marker_tag=\"own-pr-ci-failed\"``)."
)
_MARKER_TAG_EMPTY_REASON = (
    "resolve_claude_command_path call passes "
    "``marker_tag=\"\"`` — an empty marker tag "
    "cannot match any AGNOSTIC CORE block, so "
    "every existing candidate is rejected and "
    "the resolver falls through to ``raise "
    "FileNotFoundError`` instead of validating. "
    "Pass a real tag value."
)
_MARKER_TAG_NON_STRING_REASON = (
    "resolve_claude_command_path call passes "
    "a non-string literal to ``marker_tag=`` — "
    "the resolver expects a real marker tag "
    "string naming the AGNOSTIC CORE block. "
    "Pass a non-empty string literal such as "
    "``marker_tag=\"own-pr\"``."
)
_MARKER_TAG_NON_LITERAL_REASON = (
    "resolve_claude_command_path call passes a "
    "non-literal ``marker_tag`` expression. The "
    "contract can only prove marker validation "
    "when the callsite provides a verifiable "
    "non-empty string literal; a name/expression "
    "could evaluate to ``None`` or ``\"\"`` and "
    "silently defeat the fallback at runtime. "
    "Inline the concrete marker tag string at the "
    "call site."
)
_DOUBLE_SPLAT_REASON = (
    "resolve_claude_command_path call uses ``**kwargs`` "
    "splat without an explicit ``marker_tag`` kwarg — "
    "the contract cannot verify what's in the dict at "
    "runtime. Pass ``marker_tag`` explicitly at the "
    "call site (e.g. ``marker_tag=\"own-pr\"``) so the "
    "marker-validation fallback fires for sure."
)
_MISSING_MARKER_TAG_REASON = (
    "resolve_claude_command_path call is missing "
    "``marker_tag=`` kwarg. Production callers MUST "
    "pass ``marker_tag`` so a stale prompt file (no "
    "AGNOSTIC CORE markers) is rejected and the "
    "runner-checkout fallback fires; without it "
    "hstack#548's failure mode silently re-emerges."
)


def _resolve_calls_missing_marker_tag(
    source: str, *, line_offset: int = 0
) -> list[tuple[int, str]]:
    """Parse ``source`` as Python and return ``(line_no, reason)`` tuples
    for every ``resolve_claude_command_path(...)`` call whose kwargs do
    NOT include ``marker_tag``.

    ``line_offset`` is added to each reported ``line_no`` so callers
    that extracted ``source`` from a larger file (e.g. a ``<<'PY'``
    heredoc inside a shell script) can map the line number back to the
    enclosing file.

    A ``SyntaxError`` from :func:`ast.parse` returns one diagnostic
    naming the parse failure rather than silently passing.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [_syntax_error_finding(exc, line_offset)]
    bound_names = _collect_bound_names(tree)
    findings: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        # Match (a) any name bound to resolve_claude_command_path
        # (literal or aliased import), or (b) ``module.resolve_claude_command_path(...)``
        # attribute access (any module name; we don't validate the
        # import path beyond the attr name).
        if not _is_resolve_reference(node.func, bound_names):
            continue
        findings.extend(_call_findings(node, line_offset))
    return findings


def _syntax_error_finding(exc: SyntaxError, line_offset: int) -> tuple[int, str]:
    """Name an unparseable source instead of silently passing it."""
    line_no = (exc.lineno or 1) + line_offset
    return (
        line_no,
        f"could not parse as Python (SyntaxError: {exc.msg!s} "
        f"at offset line {exc.lineno!s}); contract cannot "
        f"verify resolve_claude_command_path callsites until "
        f"the parse failure is fixed.",
    )


def _is_resolve_reference(node: ast.AST, bound_names: set[str]) -> bool:
    """True when ``node`` names the resolver directly, by alias, or as an attribute."""
    return (
        isinstance(node, ast.Name)
        and node.id in bound_names
        or isinstance(node, ast.Attribute)
        and node.attr == _RESOLVE_NAME
    )


def _iter_name_targets(target: ast.expr) -> list[str]:
    """Return every plain name an assignment target binds (tuples/lists unpacked)."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for elt in target.elts:
            names.extend(_iter_name_targets(elt))
        return names
    return []


def _collect_bound_names(tree: ast.AST) -> set[str]:
    """Collect every name the source binds to ``resolve_claude_command_path``.

    Coverage must extend beyond ``from x import ... as alias`` to local
    assignment aliases (e.g. ``resolver = resolve_claude_command_path`` or
    ``resolver = imported_alias``), otherwise a future caller can route the
    invocation through the alias and evade the contract (#555 review
    MEDIUM-2 / round-3).
    """
    bound_names: set[str] = {_RESOLVE_NAME}
    changed = True
    while changed:
        changed = False
        for alias_node in ast.walk(tree):
            for name in _alias_names(alias_node, bound_names):
                if name not in bound_names:
                    bound_names.add(name)
                    changed = True
    return bound_names


def _alias_names(node: ast.AST, bound_names: set[str]) -> list[str]:
    """Return the names ``node`` binds to the resolver (import alias or assignment)."""
    if isinstance(node, ast.ImportFrom):
        return [alias.asname or alias.name for alias in node.names if alias.name == _RESOLVE_NAME]
    if isinstance(node, ast.Assign):
        if not _is_resolve_reference(node.value, bound_names):
            return []
        return [name for target in node.targets for name in _iter_name_targets(target)]
    if isinstance(node, ast.AnnAssign):
        if node.value is None or not _is_resolve_reference(node.value, bound_names):
            return []
        return _iter_name_targets(node.target)
    return []


def _call_findings(node: ast.Call, line_offset: int) -> list[tuple[int, str]]:
    """Return the finding (if any) for one resolver call's ``marker_tag`` kwarg."""
    # ``**kwargs`` splats appear as ``ast.keyword`` with ``arg is None``;
    # we cannot statically verify what's in the dict, so flag those
    # callsites instead of silently passing them.
    has_double_splat = any(kw.arg is None for kw in node.keywords)
    marker_tag_kw = next((kw for kw in node.keywords if kw.arg == "marker_tag"), None)
    line_no = (node.lineno or 1) + line_offset
    if marker_tag_kw is not None:
        reason = _marker_tag_value_reason(marker_tag_kw.value)
        return [] if reason is None else [(line_no, reason)]
    if has_double_splat:
        return [(line_no, _DOUBLE_SPLAT_REASON)]
    return [(line_no, _MISSING_MARKER_TAG_REASON)]


def _marker_tag_value_reason(value: ast.expr) -> str | None:
    """Return why a passed ``marker_tag`` value is unverifiable, or ``None`` if it is a non-empty str."""
    if not isinstance(value, ast.Constant):
        return _MARKER_TAG_NON_LITERAL_REASON
    if value.value is None:
        return _MARKER_TAG_NONE_REASON
    if isinstance(value.value, str) and value.value == "":
        return _MARKER_TAG_EMPTY_REASON
    if not isinstance(value.value, str):
        return _MARKER_TAG_NON_STRING_REASON
    return None
