#!/usr/bin/env python3
"""A ``runs-on`` this guard cannot evaluate: what it may read, and who says so.

Everything about a GitHub EXPRESSION: which contexts it reads, which of those can
become the label set, how an operator declares one a human has checked, and how
the refusal reads. The orchestrator that combines this with the label rules stays
in the guard, which needs both.

Imported by path by its sibling, which is loaded by path itself.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from collections.abc import Callable
from pathlib import Path

import yaml

# Bootstrapped by path; it owns the loader the rest of the family uses.
_spec = importlib.util.spec_from_file_location(
    "check_runner_capability_labels_structure",
    Path(__file__).resolve().parent / "check_runner_capability_labels_structure.py",
)
if _spec is None or _spec.loader is None:  # pragma: no cover - unreachable in a complete copy
    raise RuntimeError("the runner-capability guard could not load its structure module")
_structure = sys.modules.get(_spec.name) or importlib.util.module_from_spec(_spec)
if _spec.name not in sys.modules:
    sys.modules[_spec.name] = _structure
    _spec.loader.exec_module(_structure)
canonical_source = _structure.canonical_source
reachable_values = _structure.reachable_values
split_top_level = _structure.split_top_level
has_grouping_parenthesis = _structure.has_grouping_parenthesis
label_sets = _structure.label_sets
_whole_value_scalar = _structure._whole_value_scalar
parse_yaml = _structure.parse_yaml


DECLARATION_KEY = "ci_runner_expression_jobs"
# A value half that IS a producer reference, whole: the bare output, or that
# output handed straight to ``fromJSON``. Anything else -- a call taking it as one
# of several arguments, a concatenation -- computes a value the producer does not
# determine, so the producer cannot vouch for it.
_DIRECT_PRODUCER_RE = re.compile(
    r"^(?:needs\.([\w-]+)\.outputs\.runner"
    r"|(?i:fromJSON)\s*\(\s*needs\.([\w-]+)\.outputs\.runner\s*\))$"
)


class DeclarationError(RuntimeError):
    """``ci_runner_expression_jobs`` is present but is not a list of job names.

    Its own error class because the honest answer is "I could not check", not
    "I checked and found nothing declared" -- see ``expression_jobs``.
    """


def read_yaml_mapping(path: Path, what: str) -> object:
    """Parse ``path``, refusing by NAME rather than by parser traceback.

    Shared by both config readers: a syntax error in the operator config
    otherwise surfaces as a raw ``yaml`` traceback quoting a line number and not
    the file, from a guard whose entire remedy is "edit this file".
    """
    try:
        parsed = parse_yaml(path.read_text(encoding="utf-8"))
        # `or {}` collapsed `[]`, `false` and `null` into an empty mapping, so a
        # config of the wrong TYPE reached callers as "nothing configured" and
        # skipped the shape check below (round-11 review of hstack#1736).
        return {} if parsed is None else parsed
    except yaml.YAMLError as exc:
        raise DeclarationError(
            f"{path.name}: is not valid YAML, so {what} could not be read from it. "
            f"The parser said: {exc}"
        ) from exc













def array_literal_problem(
    expr: str, check_labels: Callable[[list[object], str], str | None]
) -> str | None:
    """A value half the guard CAN read, holding a label set it will not accept.

    One read rule, shared with the accounting: a value half is readable when it
    IS a quoted array or IS a quoted scalar. Round 10 kept two rules -- "is" for
    accounting, "anywhere" for refusal -- on the reasoning that a bad label set
    is evidence wherever it sits. Round 12 showed that reasoning is wrong, and
    GitHub's own semantics say why: an array INSIDE a call is an ARGUMENT, and
    the call's RESULT is what reaches ``runs-on``.

        format('{1}', fromJSON('["self-hosted","macOS","ARM64"]'), 'db')  -> 'db'
        join(fromJSON('["self","hosted"]'), '-')                          -> 'self-hosted'

    The first was REFUSED over an argument that never runs anywhere; the second
    is a bare label the argument only hints at. Neither is readable, and a guard
    that cannot evaluate calls must say so rather than guess in either
    direction: an unreadable half is UNACCOUNTED, which makes the expression
    UNRESOLVED unless a human declares it.

    ``check_labels`` is INJECTED rather than imported: this module and its caller
    are both loaded by path, and importing back would give them different copies
    of the same rule.
    """
    values = reachable_values(expr)
    if values is None:
        # Not exactly modellable, so this scan asserts nothing. The declaration
        # path still governs, and an undeclared expression is still UNRESOLVED.
        return None
    for value in values:
        for labels in label_sets(value) or ():
            problem = check_labels(labels, "(a label set inside the expression)")
            if problem:
                return problem
    return None






def _is_accounted_for(value: str, producers: list[str]) -> bool:
    """Whether this value half is POSITIVELY accounted for.

    Three ways, and only three: it IS a declared producer reference, it IS a
    quoted array, or it IS a quoted scalar. "Is", not "contains" -- the third
    time that distinction has been the finding. ``join(fromJSON('["self",
    "hosted"]'), '-')`` CONTAINS an array and evaluates to ``self-hosted``, so
    counting a nested literal as proof let a declared producer in a sibling
    branch clear it (hstack#1736 round 10).

    Accounting and refusal share these readers. Round 10 split them -- "is" here,
    "anywhere" there -- and round 12 showed the looser half refuses valid
    workflows, because an array inside a call is an argument and not the
    ``runs-on``. One rule, both scans.
    """
    direct = _DIRECT_PRODUCER_RE.match(canonical_source(value).strip())
    if direct is not None and (direct.group(1) or direct.group(2)) in producers:
        return True
    return label_sets(value) is not None


def unaccounted_values(expr: str, producers: list[str]) -> list[str]:
    """Value halves nothing has vouched for. Non-empty means UNRESOLVED.

    Asked of the HALVES, not of the context sources they mention. A source scan
    only notices a half that mentions a context; one computing its result another
    way produced no residue and vanished, so a declared producer in one branch
    cleared a sibling branch that is a bare label (hstack#1736 rounds 7-9, each
    one instance of the same gap).

    Absence of evidence is not evidence of absence: every half must be accounted
    for POSITIVELY.
    """
    values = reachable_values(expr)
    if values is None:
        # Not modellable: `value_producers` returns nothing either, so the caller
        # never reaches the resolve branch and the expression is UNRESOLVED.
        return []
    return sorted({value.strip() for value in values if not _is_accounted_for(value, producers)})


def value_producers(expr: str) -> list[str]:
    """Producer jobs whose output can REACH the runs-on.

    Two rules, both learned the hard way (hstack#1736 rounds 7 and 8):

    * value halves ONLY -- a producer named in a condition never reaches the
      runs-on, and counting it judged an always-hosted expression by the
      self-hosted label rules;
    * the half must BE the reference, not contain it -- ``format('{1}',
      needs.p.outputs.runner, 'self-hosted')`` returns argument 1, so a mention
      there waved a bare label past the check.

    A producer declaration says what THAT job emits. It cannot speak for a value
    merely computed near it.
    """
    values = reachable_values(expr)
    if values is None:
        return []
    names = set()
    for value in values:
        found = _DIRECT_PRODUCER_RE.match(canonical_source(value).strip())
        if found is None:
            # The value half MENTIONS no producer, or mentions one without being
            # it. Either way this scan contributes nothing; the caller then has
            # a residue it cannot account for and the expression is UNRESOLVED.
            continue
        names.add(found.group(1) or found.group(2))
    return sorted(names)

def _unresolved(expr: str, why: str) -> str:
    return f"runs-on is the expression {expr.strip()!r} — UNRESOLVED, not approved: {why}"

def _how_to_declare(key: str, workflow: str, producers: list[str], declared: list[str]) -> str:
    """Why an undeclared expression is refused, and the two ways out."""
    missing = [f"{workflow}:{name}" for name in producers if f"{workflow}:{name}" not in declared]
    unnamed = f" nor {missing!r}" if missing else ""
    return (
        f"this guard cannot evaluate a GitHub expression, and neither {key!r}{unnamed} is listed in "
        f"{DECLARATION_KEY} in .hstack.yaml. Write the labels literally, or declare it there — as "
        "'<workflow-file>:<job-id>', since GitHub scopes job ids per workflow — once a human has "
        "confirmed every value the expression can take names a capability"
    )

DEFAULT_CONFIG_LABELS = ("self-hosted", "macOS", "ARM64")


def config_labels(root: Path) -> tuple[list[object], str]:
    """``ci_self_hosted_runner_labels`` from ``.hstack.yaml``, and its origin."""
    path = root / ".hstack.yaml"
    if not path.is_file():
        return list(DEFAULT_CONFIG_LABELS), f"{path.name} absent (hstack default)"
    raw = read_yaml_mapping(path, "ci_self_hosted_runner_labels")
    if not isinstance(raw, dict) or "ci_self_hosted_runner_labels" not in raw:
        return list(DEFAULT_CONFIG_LABELS), f"{path.name} sets no ci_self_hosted_runner_labels (hstack default)"
    value = raw["ci_self_hosted_runner_labels"]
    if not isinstance(value, list):
        return [], f"{path.name}: ci_self_hosted_runner_labels is {type(value).__name__}, not a list"
    # Items AS CONFIGURED: `str()` made a `null` in the knob a capability.
    return list(value), f"{path.name}: ci_self_hosted_runner_labels"


def expression_jobs(root: Path) -> list[str]:
    """Job names whose computed ``runs-on`` a human has verified.

Entries are ``<workflow-file>:<job-id>`` -- GitHub scopes job ids per workflow,
    so a bare ``build`` would let a checked expression in one file vouch for an
    unrelated ``build`` in another (review of hstack#1736).

    A name clears an expression in two directions, because both are the same
    claim seen from different ends: the job that CONSUMES the expression
    (``ci.yml:deploy``, whose runs-on is a conditional), or the job that
    PRODUCES the value it reads (``ci.yml:select-runner``, whose ``runner``
    output is rendered from ``ci_self_hosted_runner_labels``). Declaring the
    producer covers every job in that file which reads it.

    Nothing infers this. The value comes from a shell step, usually in a
    reusable workflow, and no walk over the YAML reaches it.
    """
    path = root / ".hstack.yaml"
    if not path.is_file():
        return []
    raw = read_yaml_mapping(path, DECLARATION_KEY)
    if not isinstance(raw, dict):
        # Same reasoning as the malformed-KEY branch below, which round 5 fixed
        # and this branch was left out of: reading an unusable config as "nothing
        # is declared" reports every computed runs-on in the repository as
        # undeclared and names none of them the actual cause.
        raise DeclarationError(
            f"{path.name}: parsed as {type(raw).__name__}, not a mapping, so no "
            f"{DECLARATION_KEY} could be read from it. A configuration file this "
            f"guard cannot read is not the same as one that declares nothing."
        )
    if DECLARATION_KEY not in raw:
        return []
    declared = raw[DECLARATION_KEY]
    if not isinstance(declared, list):
        # `else []` read a malformed value as "nothing is declared", so a
        # scalar or a null here produced the generic "not listed" refusal on
        # every expression job in the repository — naming none of them the real
        # cause, which is one typo in one key (round-5 review of hstack#1736).
        # It is not a violation but an "I could not check": the operator may
        # have declared the very job being refused.
        raise DeclarationError(
            f"{path.name}: {DECLARATION_KEY} is {type(declared).__name__}, not a list. "
            f"It must be a list of '<workflow-file>:<job-id>' strings. Refusing to read a "
            f"malformed value as 'nothing is declared', because that silently refuses every "
            f"expression a human has already checked."
        )
    _require_string_entries(path, declared)
    return [str(item) for item in declared]


def _require_string_entries(path: Path, declared: list[object]) -> None:
    """Refuse the first non-string declaration entry, naming its position and the near-miss YAML shape."""
    for position, item in enumerate(declared):
        if isinstance(item, str):
            continue
        # `str(item)` turned `- ci.yml: build` -- a mapping, which is what that
        # YAML line actually means -- into the literal "{'ci.yml': 'build'}",
        # which matches no job and produced the generic undeclared-job refusal
        # instead of naming the entry (round-6 review of hstack#1736). The
        # near-miss shape is the one worth naming, because it looks right.
        raise DeclarationError(
            f"{path.name}: {DECLARATION_KEY}[{position}] is {type(item).__name__}, not a string. "
            f"Each entry must be '<workflow-file>:<job-id>', quoted so YAML does not read the "
            f"colon as a mapping — write \"- 'ci.yml:build'\", not '- ci.yml: build'. Got {item!r}."
        )
