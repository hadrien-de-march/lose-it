#!/usr/bin/env python3
"""The SHAPE of a GitHub expression: what its operators join, and what a value IS.

Pure text analysis, and deliberately nothing else — no configuration, no
declarations, no refusal prose. That is what makes the seam worth having: these
functions answer "what can this expression evaluate to" and can be reasoned
about, and mutated, without any of the policy that sits on top of them.

Loaded by path, like its siblings.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import yaml


def load_sibling(name: str) -> ModuleType:
    """Load a by-path sibling of this file, reusing an already-loaded copy.

    Every file in this family is loaded by PATH: the guard ships as a symlink
    under ``scripts/`` and again as a template copy, so ``import`` cannot find
    its siblings on ``sys.path``. One loader for all of them, here because this
    module is the only one that depends on nothing.
    """
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"the runner-capability guard could not load {path}")
    module = importlib.util.module_from_spec(spec)
    # Registered BEFORE exec: `@dataclass` resolves annotations through
    # `sys.modules[cls.__module__]` on 3.12+, and a module not yet there makes
    # the decorator raise instead of the class being built.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except FileNotFoundError as exc:
        # `spec_from_file_location` returns a loader for a path that is not
        # there, so the guard above passes and the failure lands here naming
        # only the path. These files ship together and are copied together; a
        # reader who sees this is almost always looking at a partial copy.
        raise RuntimeError(
            f"the runner-capability guard could not load {path}. Every file in this "
            "family ships beside the others and they must be copied together -- a "
            "copy of one alone cannot run."
        ) from exc
    return module

_BRACKET_DEREF_RE = re.compile(r"""\[\s*(?:'([^']*)'|"([^"]*)")\s*\]""")


def canonical_source(text: str) -> str:
    """One spelling for a context reference, so the two forms compare equal.

    GitHub accepts ``needs.p.outputs.runner`` and ``needs['p'].outputs.runner``
    for the same value. Recognising both is not enough while the accounting
    compares raw text: normalise before every comparison, or a producer written
    one way never matches a key built the other (hstack#1736 round 5).
    """
    return _BRACKET_DEREF_RE.sub(
        lambda m: "." + (m.group(1) if m.group(1) is not None else m.group(2)), text
    )


def split_top_level(text: str, operator: str) -> list[str]:
    """Split on ``operator`` only where it joins the expression's own operands.

    That means: not inside parentheses, and not inside a quoted string. Three
    review rounds of this module were one bug wearing three faces, and all three
    were ``str.split`` being unable to see structure --

      * ``A && B && C`` splits at the FIRST ``&&``, so ``B`` came back as part
        of the value when it is a condition (round 5);
      * ``A && (X || Y) && Z`` splits at the ``||`` INSIDE the parentheses, so a
        condition group was torn into two bogus alternatives (round 6);
      * ``'a || b'`` splits inside a string literal, which is not an operator at
        all.

    One depth-and-quote-aware pass answers all three, so the next construct of
    this family does not become a fourth round.
    """
    parts: list[str] = []
    depth = 0
    quote = ""
    start = 0
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            # A doubled quote is GitHub's escape; closing then reopening on the
            # next character reaches the same place for splitting purposes.
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            # `max` rather than a bare decrement: a malformed expression must
            # not drive the depth negative and re-enable splitting inside the
            # remaining parentheses.
            depth = max(0, depth - 1)
        elif depth == 0 and text.startswith(operator, index):
            parts.append(text[start:index])
            index += len(operator)
            start = index
            continue
        index += 1
    parts.append(text[start:])
    return parts


def has_grouping_parenthesis(text: str) -> bool:
    """Whether ``text`` groups sub-expressions with parentheses.

    A ``(`` directly after an identifier character is a CALL -- ``fromJSON(...)``,
    ``contains(...)`` -- whose inner parentheses the operator split already steps
    over. A ``(`` anywhere else GROUPS, and grouping is the one thing a flat
    split cannot represent at all.

    Quoted text is skipped, so a parenthesis inside a string literal is not
    mistaken for structure.
    """
    quote = ""
    previous = ""
    for char in text:
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "(" and not (previous.isalnum() or previous == "_"):
            return True
        if not char.isspace():
            previous = char
    return False


def _value_alternatives(expr: str) -> list[str]:
    """The parts of ``expr`` whose value can BECOME the runs-on.

    GitHub's ternary idiom is ``condition && value || value``, so an expression
    is a chain of ``||`` alternatives and, inside each, the value is the LAST
    ``&&`` conjunct: ``&&`` is left-associative, and an earlier conjunct can only
    be the result by being falsy, which no label set is.

    Assumes a FLAT operator structure and does NOT check for one. Call
    ``reachable_values``, which establishes that first.
    """
    body = _bare_body(expr)
    return [
        split_top_level(alternative, "&&")[-1]
        for alternative in split_top_level(body, "||")
    ]


def _bare_body(expr: str) -> str:
    """``expr`` without its ``${{ }}`` wrapper, if it has one."""
    body = expr
    for opener, closer in (("${{", "}}"),):
        body = body.replace(opener, " ").replace(closer, " ")
    return body


def _peel_redundant_parentheses(text: str) -> str:
    """Drop parentheses that wrap the WHOLE expression and group nothing.

    ``(needs.p.outputs.runner)`` is one reference in brackets, not a grouping —
    abstaining on it made a DECLARED producer report UNRESOLVED (round-17 review
    of hstack#1736). ``(a || b) && c`` keeps its parentheses, because there the
    first ``(`` does NOT close at the end and the paren really does group.

    Bounded by the text length, so a pathological input cannot spin.
    """
    body = text.strip()
    while body.startswith("(") and body.endswith(")"):
        depth = 0
        quote = ""
        for index, char in enumerate(body):
            # Quoted text is skipped, exactly as `split_top_level` and
            # `has_grouping_parenthesis` skip it. Counting a `)` inside a string
            # made `(true && 'self-hosted' || 'foo)')` look grouped, so the scan
            # abstained and a declaration covered a bare label set that is right
            # there in the file (round-18 review of hstack#1736).
            if quote:
                quote = "" if char == quote else quote
                continue
            if char in "'\"":
                quote = char
                continue
            depth += (char == "(") - (char == ")")
            if depth == 0 and index != len(body) - 1:
                # The opening paren closes before the end, so it groups.
                return body
        if quote:
            # Unbalanced quoting: not something this model can read.
            return body
        body = body[1:-1].strip()
    return body


def reachable_values(expr: str) -> list[str] | None:
    """The values that can BECOME the runs-on, or ``None`` for "I cannot say".

    ``None`` is the point. Where the structure is a flat ``cond && value ||
    value`` chain the reachable set is EXACT and every scan may rely on it.
    Where the expression GROUPS, no flat model can compute that set at all, and
    guessing produced a false refusal in one direction and a false pass in the
    other (hstack#1736 rounds 4-7, which asked for opposite treatments of the
    same construct).

    Abstaining is not approving: an unreadable expression falls through to the
    declaration, and an undeclared one is still UNRESOLVED.
    """
    body = _peel_redundant_parentheses(_bare_body(expr))
    if has_grouping_parenthesis(body):
        return None
    return _value_alternatives(body)




# GitHub expression FUNCTION names are case-insensitive, and whitespace may sit
# between the name and its parenthesis. Matching `fromJSON(` literally let
# `fromJson('["self-hosted","macOS","ARM64"]')` skip the literal-label check
# entirely (round-15 review of hstack#1736). Only the NAME is case-folded: the
# context and property names elsewhere are a separate question this finding did
# not raise.
_FROM_JSON_RE = re.compile(r"(?i:fromJSON)\s*\(")


def _quoted_array(text: str) -> list[object] | None:
    """A quoted JSON array and nothing else.

    Items come back AS PARSED. Stringifying them turned `null` into `"None"`,
    which reads as a capability — the same laundering round 13 removed from the
    two `runs-on` shapes and left here (round-14 review of hstack#1736).
    """
    stripped = text.strip()
    if len(stripped) < 2 or stripped[0] != stripped[-1] or stripped[0] not in "'\"":
        return None
    try:
        parsed = parse_yaml(stripped[1:-1])
    except yaml.YAMLError:
        # A malformed literal is not a label set. Returning None makes the value
        # UNREADABLE, which the caller already reports with the workflow and job
        # in hand; raising here would surface a parser traceback naming neither.
        return None
    return list(parsed) if isinstance(parsed, list) else None


def label_sets(value: str) -> list[list[object]] | None:
    """Every label set this value half can denote, or ``None`` if unreadable.

    A list because ``fromJSON`` is descended into: it is the ONE call this guard
    understands, since it is how GitHub is handed a label set, so its argument
    sits in VALUE position and can itself be a ternary --

        fromJSON(inputs.hosted && '["ubuntu-latest"]' || '["self-hosted","macOS","ARM64"]')

    is two reachable sets, and treating the call as opaque would let a
    declaration vouch for the bare one inside it. Every OTHER call returns
    something this guard cannot compute, so it stays unreadable: ``format`` and
    ``join`` take label-shaped ARGUMENTS and return something else entirely.

    ``None`` (unreadable) is not refusal. It makes the half UNACCOUNTED, which
    makes the expression UNRESOLVED unless a human declares it.
    """
    stripped = value.strip()
    opener = _FROM_JSON_RE.match(stripped)
    if opener and stripped.endswith(")"):
        inner = stripped[opener.end() : -1]
        alternatives = reachable_values(inner)
        if alternatives is None:
            return None
        sets: list[list[object]] = []
        for alternative in alternatives:
            parsed = _quoted_array(alternative)
            if parsed is None:
                # One branch unreadable means the value is unreadable: a partial
                # answer here would vouch for the branches it could parse.
                return None
            sets.append(parsed)
        return sets or None
    single = _quoted_array(stripped)
    if single is not None:
        return [single]
    scalar = _whole_value_scalar(stripped)
    return [[scalar]] if scalar is not None else None


def _whole_value_scalar(value: str) -> str | None:
    """A quoted string that IS the whole value half, so it IS the runs-on.

    ``inputs.arch == 'ARM64'`` is a comparison OPERAND and stays unread -- but
    that is a rule about conditions. In a VALUE half a bare quoted string is the
    label set (hstack#1736 round 7).

    "Whole" is load-bearing: a quoted string inside a call is an argument, so
    ``format('{0}-latest', 'ubuntu')`` is not read.
    """
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in "'\"":
        inner = stripped[1:-1]
        return None if stripped[0] in inner else inner
    return None


_BOOL_TAG = "tag:yaml.org,2002:bool"
# YAML 1.2 spells exactly two booleans. YAML 1.1 also spells `yes`, `no`, `on`,
# `off`, `y` and `n`, and PyYAML implements 1.1.
_YAML_12_BOOL = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")


class GitHubYaml(yaml.SafeLoader):
    """A loader that reads what GitHub reads, not what PyYAML defaults to.

    GitHub Actions parses YAML 1.2; PyYAML parses YAML 1.1, where `yes`, `no`,
    `on`, `off`, `y` and `n` are BOOLEANS. So a workflow with a job id `yes`
    reached this guard as the key `True`: a declaration for `ci.yml:yes` was
    then looked up as `ci.yml:True`, missed, and the guard refused a job the
    operator HAD declared while naming a job the file does not contain
    (round-19 review of hstack#1736).

    Mapping keys are additionally kept as their SOURCE TEXT, because the same
    rename survives the 1.2 schema for the two words it does keep: a job id is a
    NAME, and `true:` is a job GitHub is perfectly willing to run.
    """


GitHubYaml.yaml_implicit_resolvers = {
    initial: [(tag, regexp) for tag, regexp in resolvers if tag != _BOOL_TAG]
    for initial, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
# Same reason as `build` below: the PyYAML registration hooks carry no
# annotations, and an untyped call in a strict module is an error rather
# than a silent `Any` leak.
_add_resolver: Callable[[str, re.Pattern[str], list[str]], None] = (
    GitHubYaml.add_implicit_resolver
)
_add_resolver(_BOOL_TAG, _YAML_12_BOOL, list("tTfF"))


def _source_text_keys(loader: GitHubYaml, node: yaml.MappingNode) -> Iterator[dict[object, object]]:
    """PyYAML's own map constructor, with scalar KEYS taken from the source.

    Kept a generator, and kept two-pass, for the reason PyYAML's is: yielding
    the mapping before filling it is what lets a document refer back to it.
    """
    mapping: dict[object, object] = {}
    yield mapping
    loader.flatten_mapping(node)
    # PyYAML ships no annotation for `construct_object`, and an untyped call in
    # a strict-typed module is an error rather than a silent `Any` leak.
    build: Callable[[yaml.Node], object] = loader.construct_object
    for key_node, value_node in node.value:
        key = key_node.value if isinstance(key_node, yaml.ScalarNode) else build(key_node)
        mapping[key] = build(value_node)


GitHubYaml.add_constructor("tag:yaml.org,2002:map", _source_text_keys)


def parse_yaml(text: str) -> object:
    """Parse `text` the way the thing that consumes it does.

    The single YAML entry point for this guard: a second reader that kept
    PyYAML's defaults would re-introduce the rename in whichever file it read.
    """
    return yaml.load(text, Loader=GitHubYaml)
