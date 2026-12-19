"""Helpers for the own-pr prompt agnostic-core / executor-wrapper split.

The own-pr workflow is read by supported executors:

1. Claude (interactive + ``scripts/claude-own-pr-daemon.sh``) — reads
   ``templates/claude/commands/own-pr.md.j2`` (rendered) as a slash command.
2. Codex (``scripts/codex-own-pr-daemon.sh`` → Python module → legacy
   bash runner ``templates/scripts/legacy/codex-own-pr.sh.bak``) —
   loads the agnostic body via ``extract_claude_core`` +
   ``translate_claude_to_codex`` at runtime (PR C).
3. Grok (via ``grok-safe`` or direct in Grok sessions, or when
   ``OWN_PR_DAEMON_ENGINE=grok`` in the unified daemon) — uses
   ``templates/grok/commands/own-pr.md`` (Grok variant that references
   the shared agnostic core + GrokWorktrees + grok-safe guards). Pre-PR-C the
   codex runner embedded a heredoc duplicate of the claude body
   that drifted across PRs (hstack#502 → QTP #1818 was the live
   incident).

The agnostic core lives INLINE in ``templates/claude/commands/own-pr.md.j2``
between two HTML comment markers::

    <!-- BEGIN AGNOSTIC CORE: own-pr — ... -->
    ... agnostic body (executor-aware paragraphs are explicit) ...
    <!-- END AGNOSTIC CORE -->

Post-PR-C drift contract:

* The claude executor reads the marker region directly.
* The codex executor reads it via this module's
  ``extract_claude_core`` + ``translate_claude_to_codex`` and emits
  the translated body into the codex prompt. The codex bash runner's
  heredoc retains ONLY the codex-specific opener (PR metadata) and
  closer (refspec push, sidecar file, guarded-merge wrapper, extra
  instructions) — the agnostic content is shared by construction,
  no longer copy-pasted.
* :data:`RULE_CONTRACT` shifts from cross-executor parity (its
  pre-PR-C role) to within-claude-prompt regression: every key rule
  keyword must still appear in the claude marker region, otherwise
  someone deleted a rule from canonical and the codex body would
  inherit the deletion. The contract test fires loud with the
  missing rule name.

This is the runtime-include path the original 4-PR plan called
"PR C". The pre-PR-C drift contract (keyword-parity across two
embedded copies) is preserved as :func:`assert_rule_parity` for
historical reference but is no longer the primary mechanism.

Only the runtime-include surface lives here; the contract checks are
split into sibling ``_own_pr_prompt_*`` modules and re-exported lazily
(see :data:`_LAZY_EXPORTS`), so every historical import keeps working.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType
from typing import TextIO

CORE_BEGIN_PREFIX = "<!-- BEGIN AGNOSTIC CORE: "
CORE_END = "<!-- END AGNOSTIC CORE -->"


def _core_begin_pattern(marker_tag: str) -> re.Pattern[str]:
    """Return a regex that matches an exact BEGIN marker tag.

    A prompt body wraps its agnostic region with::

        <!-- BEGIN AGNOSTIC CORE: <marker_tag> ... -->
        ... agnostic body ...
        <!-- END AGNOSTIC CORE -->

    so multiple prompt files (own-pr, own-pr-ci-failed, future
    siblings) coexist without prefix collisions (`own-pr` must NOT
    match `own-pr-ci-failed`).
    """
    return re.compile(
        rf"^{re.escape(CORE_BEGIN_PREFIX)}{re.escape(marker_tag)}(?:\s|-->)",
        flags=re.MULTILINE,
    )


def extract_claude_core(claude_prompt_path: Path | str, marker_tag: str = "own-pr") -> str:
    """Return the agnostic-core region of a claude prompt body.

    The default ``marker_tag="own-pr"`` matches the canonical own-pr
    slash command. Pass ``marker_tag="own-pr-ci-failed"`` (or other
    sibling tags) to extract from sibling prompts that adopt the same
    BEGIN/END marker convention.

    Accepts ``str`` paths in addition to :class:`pathlib.Path` so the
    codex bash runner's inline ``python3 -c`` call site can pass a
    shell-quoted path directly without an extra ``Path()`` wrap. The
    runtime include needs every readability inch we can give it.

    Raises ``ValueError`` if the markers are missing or out of order
    (a load-bearing condition the contract test must surface as a
    test failure rather than silently returning empty content).
    """
    claude_prompt_path = Path(claude_prompt_path)
    body = claude_prompt_path.read_text(encoding="utf-8")
    begin_match = _core_begin_pattern(marker_tag).search(body)
    begin_idx = begin_match.start() if begin_match is not None else -1
    end_idx = body.find(CORE_END, begin_idx if begin_idx >= 0 else 0)
    if begin_idx < 0 or end_idx < 0 or end_idx <= begin_idx:
        raise ValueError(
            f"agnostic-core markers missing or out of order in "
            f"{claude_prompt_path!s}: BEGIN={begin_idx} END={end_idx}. "
            f"The prompt must wrap its agnostic body with an exact "
            f"BEGIN tag for {marker_tag!r} followed by {CORE_END!r} "
            f"so sibling prompt tags cannot collide and the prompt-body "
            f"contract test can pin rule preservation."
        )
    section = body[begin_idx:end_idx]
    after_begin = section.find("-->")
    if after_begin < 0:
        raise ValueError(
            f"BEGIN AGNOSTIC CORE marker malformed in "
            f"{claude_prompt_path!s} (no ``-->`` close on the BEGIN line)"
        )
    return section[after_begin + len("-->") :].strip("\n")


def extract_codex_prompt_heredoc(codex_legacy_path: Path) -> str:
    """Return the codex prompt heredoc body from the legacy bash runner.

    Pre-PR-C the codex runner embedded a single ``cat >"$prompt_file"
    <<EOF`` heredoc that contained both the codex-specific opener and
    the agnostic body. Post-PR-C the runner emits the agnostic body
    via :func:`extract_claude_core` + :func:`translate_claude_to_codex`
    at runtime, so this function only sees the (smaller) opener
    heredoc that carries the PR metadata. We return the FIRST such
    heredoc so legacy callers (the historical ``assert_rule_parity``)
    stay structurally valid even though their assertions no longer
    fire — the canonical drift gate is now
    :func:`assert_canonical_rules_in_claude_core`.

    Raises ``ValueError`` if no recognizable heredoc is present (the
    runner shape changed in a way the legacy callers don't expect).
    """
    body = codex_legacy_path.read_text(encoding="utf-8")
    match = re.search(
        r'cat >"\$prompt_file" <<EOF\n(.*?)\nEOF\n',
        body,
        flags=re.DOTALL,
    )
    if match is None:
        raise ValueError(
            f'codex prompt heredoc not found in {codex_legacy_path!s} '
            f'(expected ``cat >"$prompt_file" <<EOF`` ... ``EOF`` block; '
            f'post-PR-C the opener heredoc remains, the agnostic body '
            f'is loaded via extract_claude_core at runtime)'
        )
    return match.group(1)


# Placeholders the claude marker region uses in shell snippets to
# denote runtime-substituted values, with their codex-side bash
# equivalents. The translator below substitutes these to concrete
# values when the codex bash runner emits the agnostic body, so the
# rendered prompt arrives at codex with no placeholders left to
# resolve.
#
# Adding a placeholder: add it here AND make sure the claude marker
# region uses the canonical claude-side string (``<pr>`` etc.). The
# renderer fails closed if a value isn't supplied for a known
# placeholder.
_CLAUDE_TO_CODEX_PLACEHOLDERS: tuple[tuple[str, str], ...] = (
    ("<pr>", "pr_number"),
    ("<owner/repo>", "repo"),
)


def translate_claude_to_codex(
    body: str,
    *,
    pr_number: str,
    repo: str,
) -> str:
    """Substitute claude-side placeholders for concrete codex values.

    The claude marker region uses ``<pr>`` and ``<owner/repo>``
    placeholders in inline shell snippets so a human reader sees a
    literal example. The codex executor needs the concrete values
    spelled out — codex doesn't expand placeholders the way a slash
    command does. This translator does the substitution at runtime
    inside the codex bash runner.

    Mapping (also enumerated in :data:`_CLAUDE_TO_CODEX_PLACEHOLDERS`):

    * ``<pr>`` → the concrete PR number (e.g. ``520``).
    * ``<owner/repo>`` → the GitHub slug (e.g. ``hadrien-de-march/hstack``).

    Adding a new placeholder requires updating this function's
    keyword args, the placeholder list, and (most importantly) the
    canonical claude marker region to use the new placeholder.
    """
    if not pr_number:
        raise ValueError("translate_claude_to_codex: pr_number is required")
    if not repo:
        raise ValueError("translate_claude_to_codex: repo is required")
    values: dict[str, str] = {"pr_number": pr_number, "repo": repo}
    out = body
    for placeholder, key in _CLAUDE_TO_CODEX_PLACEHOLDERS:
        out = out.replace(placeholder, values[key])
    return out


def resolve_claude_command_path(
    repo_root: Path | str,
    *,
    command_name: str,
    marker_tag: str,
    fallback_roots: tuple[Path | str, ...] = (),
    diagnostic_stream: TextIO | None = None,
) -> Path:
    """Return the synced or source-checkout claude command path.

    ``marker_tag`` is REQUIRED at the signature level (no default, not
    Optional). This is the architectural fix for the hstack#553 →
    hstack#554 → hstack#555 cascade of static-analysis bypasses on the
    AST contract test: every cycle the reviewer surfaced a NEW way to
    defeat the contract (substring-vs-kwarg, ``=None``, ``=""``,
    aliased imports, assignment aliases, non-literal expressions, ...).
    Static AST inspection of Python is fundamentally limited; making
    ``marker_tag`` part of the signature shifts enforcement to mypy +
    runtime, which closes EVERY bypass class at once: aliasing, getattr,
    dynamic dispatch, ``**kwargs`` splats, etc. all hit the runtime
    check below or a mypy ``unexpected keyword argument`` / ``missing
    positional argument`` error.

    Consumer repos receive claude commands at ``.claude/commands/*``
    via ``hstack sync``. The hstack source repo itself keeps the
    canonical editable copy under ``templates/claude/commands/*``.
    The codex runner must support BOTH layouts because it runs in
    source checkouts during hstack development and in synced consumer
    repos after release.

    ``fallback_roots`` lets callers search the executing runner's
    checkout AFTER the checked-out target repo. This is load-bearing
    for the hstack#85 shared-runner fallback: the claimed worktree can
    predate the prompt/helper files, while the shared checkout that
    supplied the executing ``.bak`` does ship them.

    ``marker_tag`` validates candidates by extracting their AGNOSTIC
    CORE marker region before returning. This is the safe path for
    runtime includes: an older PR worktree may already have a stale
    ``.claude/commands/own-pr.md`` without markers, but a newer
    ``fallback_roots`` checkout can still supply a valid prompt. Stale
    candidates are skipped instead of aborting the include before
    fallbacks are tried. The marker tag must be non-empty — an empty
    tag would reject every existing candidate (no AGNOSTIC CORE block
    matches the empty string) and the resolver would fall through to
    ``FileNotFoundError`` instead of validating, which is a
    runtime-crash dressed up as a marker check.

    ``diagnostic_stream`` optionally records which stale candidates were
    skipped when a later fallback wins. That makes the fallback path
    visible in executor logs instead of silently continuing after an
    invalid earlier prompt.

    Raises ``ValueError`` if ``marker_tag`` is empty (runtime guard
    against expressions that evaluate to ``""`` and slip past mypy's
    ``str`` annotation), or if every candidate is rejected as invalid.
    Raises ``FileNotFoundError`` if no candidate exists.
    """
    _require_marker_tag(marker_tag)
    candidates = _command_candidates(_dedupe_roots((repo_root, *fallback_roots)), command_name)
    rejected: list[str] = []
    for candidate in candidates:
        if candidate.is_file():
            try:
                extract_claude_core(candidate, marker_tag=marker_tag)
            except ValueError as exc:
                rejected.append(f"{candidate}: {exc}")
                continue
            if rejected and diagnostic_stream is not None:
                diagnostic_stream.write(
                    "resolve_claude_command_path: skipped invalid "
                    f"candidate(s) while resolving {command_name!r} from "
                    f"{Path(repo_root)!s}; using {candidate!s}; rejected: "
                    + "; ".join(rejected)
                    + "\n"
                )
            return candidate
    raise _no_valid_candidate_error(repo_root, command_name, marker_tag, candidates, rejected)


def _require_marker_tag(marker_tag: str) -> None:
    """Reject an empty ``marker_tag`` for :func:`resolve_claude_command_path`."""
    if not marker_tag:
        # Runtime guard for the case mypy's ``str`` annotation can't
        # catch: a non-literal expression that evaluates to ``""`` or
        # is silently coerced to an empty string at runtime. Fail
        # closed instead of falling through to FileNotFoundError, which
        # would mask the configuration error as a missing-file error.
        raise ValueError(
            "resolve_claude_command_path: marker_tag must be a non-empty "
            "string (got empty value). An empty marker tag cannot match "
            "any AGNOSTIC CORE block, so every existing candidate would "
            "be rejected and the resolver would raise FileNotFoundError "
            "instead of validating. Pass a real tag value (e.g. "
            "``marker_tag=\"own-pr\"`` or "
            "``marker_tag=\"own-pr-ci-failed\"``)."
        )


def _dedupe_roots(raw_roots: tuple[Path | str, ...]) -> list[Path]:
    """Return ``raw_roots`` as paths, dropping later duplicates of a root."""
    roots: list[Path] = []
    seen: set[str] = set()
    for raw_root in raw_roots:
        root = Path(raw_root)
        key = str(root.resolve()) if root.exists() else str(root)
        if key in seen:
            continue
        seen.add(key)
        roots.append(root)
    return roots


def _command_candidates(roots: list[Path], command_name: str) -> list[Path]:
    """Return the synced then source-checkout command path for every root."""
    candidates: list[Path] = []
    for root in roots:
        candidates.extend(
            (
                root / ".claude" / "commands" / command_name,
                root / "templates" / "claude" / "commands" / command_name,
            )
        )
    return candidates


def _no_valid_candidate_error(
    repo_root: Path | str, command_name: str, marker_tag: str, candidates: list[Path], rejected: list[str]
) -> Exception:
    """Build the error raised when no command candidate resolved."""
    joined = ", ".join(str(path) for path in candidates)
    if rejected:
        rejected_joined = "; ".join(rejected)
        return ValueError(
            f"claude command {command_name!r} was found, but no candidate "
            f"contained a valid AGNOSTIC CORE marker region for "
            f"{marker_tag!r}; rejected candidates: {rejected_joined}; "
            f"looked in: {joined}"
        )
    return FileNotFoundError(
        f"claude command {command_name!r} not found under any supported "
        f"layout for {Path(repo_root)!s}; looked in: {joined}"
    )


# The contract checks below were split out of this module (hstack#1489)
# but stay importable from it. They load LAZILY because the codex runner
# imports this file alone from a scripts directory that may predate the
# sibling modules (the shared-checkout fallback copies only this file),
# so an eager import would break the runtime include it exists to serve.
_LAZY_EXPORTS: dict[str, str] = {
    "RULE_CONTRACT": "_own_pr_prompt_rule_contracts",
    "RULE_CONTRACT_CI_FAILED": "_own_pr_prompt_rule_contracts",
    "assert_canonical_rules_in_claude_core": "_own_pr_prompt_rules",
    "assert_rule_parity": "_own_pr_prompt_rules",
    "assert_ci_failed_rule_preservation": "_own_pr_prompt_rules",
    "assert_codex_runner_uses_runtime_include": "_own_pr_prompt_runner_contract",
    "_PY_HEREDOC_PATTERN": "_own_pr_prompt_marker_scan",
    "_resolve_calls_missing_marker_tag": "_own_pr_prompt_marker_tag",
    "assert_production_resolve_callers_pass_marker_tag": "_own_pr_prompt_marker_scan",
}


def _load_sibling(module_name: str) -> ModuleType:
    """Import a split-out sibling module from this file's directory."""
    loaded = sys.modules.get(module_name)
    if loaded is not None:
        return loaded
    module_path = Path(__file__).resolve().parent / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{__name__}: could not load {module_name} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def __getattr__(name: str) -> object:
    """Resolve a split-out contract name from its sibling module (PEP 562)."""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(_load_sibling(module_name), name)
