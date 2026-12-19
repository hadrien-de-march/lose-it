#!/usr/bin/env python3
"""The expression layer of ``check_runner_targets.py`` (hstack#4937): which ``${{ ... }}`` in a label it accepts.

The guard fails closed on every expression but an EXACT form hstack's templates render, never on a token-level
reading of the expression (each such reading had a new hole per review round: an output read without ``needs``, a
boolean in place of labels). Accepted, beside a whole static matrix value (judged by the guard):

* one of ``SELECT_RUNNER_FORMS``, any whitespace between its tokens, its JSON literals (read as written) decoding to
  label lists, in a job whose own ``needs`` lists ``select-runner`` in a workflow whose ``select-runner`` job calls the
  managed reusable workflow, which emits the head's ``ci_self_hosted_runner_labels`` (judged by the guard) or
  ``["ubuntu-latest"]``;
* an expression after a literal prefix of label characters (``box-${{ matrix.box }}``, which ``linux-runners``'
  ``ci-stack-reaper.yml`` renders from ``stack_reaper.runs_on``): Actions compares each label whole, so the label is
  ``box-<value>``, a custom label like ``pool-macos-transition``; neither ``macOS`` nor a ``macos-<image>`` starts
  with that prefix.

Imported by its sibling from the same directory.
"""

from __future__ import annotations

import json
import re
from typing import cast

SELECT_RUNNER_JOB = "select-runner"
SELECT_RUNNER_USES = "./.github/workflows/select-runner.yml"
#: Where a JSON label list literal stands in a form: ``fromJSON('<< ci_gate_runner_labels_json >>')`` renders one.
LABELS = "<labels>"
#: The ``runs-on`` expressions ``templates/ci/workflows/ci.yml.j2`` renders: ``resolve-pr``, ``select-lanes``,
#: ``shellcheck`` and ``quality`` (no gate labels) take the first; ``quality`` with ``ci_gate_runner_labels`` the
#: second; the ``ci`` roll-up the third. A label matches one with any whitespace between two tokens and names in any
#: case, as Actions' lexer reads it; quoted literals are matched as written. Add a form here when a template
#: renders one.
SELECT_RUNNER_FORMS = (
    "${{ fromJSON(needs.select-runner.outputs.runner) }}",
    "${{ startsWith(needs.select-runner.outputs.selected, 'self-hosted') && fromJSON('<labels>') "
    "|| fromJSON(needs.select-runner.outputs.runner) }}",
    "${{ needs.select-runner.outputs.runner && fromJSON(needs.select-runner.outputs.runner) "
    "|| fromJSON('<labels>') }}",
)
#: The tokens of a form: delimiters, operators, quoted literals, punctuation (``.`` included) and names.
_FORM_TOKEN = re.compile(r"\$\{\{|\}\}|&&|\|\||'[^']*'|[(),.]|[A-Za-z_][\w-]*")


def _form_pattern(form: str) -> re.Pattern[str]:
    """``form`` as a pattern allowing whitespace at every token boundary; the ``LABELS`` literal captures its text."""
    tokens = _FORM_TOKEN.findall(form)
    if "".join(tokens) != form.replace(" ", ""):
        raise RuntimeError(f"check_runner_targets_expr: SELECT_RUNNER_FORMS entry {form!r} has a token it cannot read")
    parts = ["'([^']*)'" if token == f"'{LABELS}'" else re.escape(token) for token in tokens]
    return re.compile(r"\s*".join(parts), re.IGNORECASE)


_FORMS = tuple(_form_pattern(form) for form in SELECT_RUNNER_FORMS)
_LABEL_PREFIX = re.compile(r"[A-Za-z0-9_.-]+")


class UnreadableLiteral(ValueError):
    """A ``SELECT_RUNNER_FORMS`` label whose JSON literal is no label list; the message names the literal and why."""


def static_labels(value: object) -> bool:
    """Whether a value is a label or a list of labels, each a non-empty string not built by an expression."""
    items = cast(list[object], value) if isinstance(value, list) else [value]
    return bool(items) and all(isinstance(item, str) and item and "${{" not in item for item in items)


def _label_list(literal: str) -> list[object]:
    """``literal`` decoded as Actions' ``fromJSON`` decodes it, which must give a list of labels."""
    try:
        decoded = cast(object, json.loads(literal))
    except json.JSONDecodeError as error:
        raise UnreadableLiteral(f"the fromJSON literal {literal!r} is not JSON: {error}") from error
    if not isinstance(decoded, list) or not static_labels(decoded):
        raise UnreadableLiteral(f"the fromJSON literal {literal!r} decodes to {decoded!r}, not a list of labels")
    return cast(list[object], decoded)


def select_runner_labels(text: str) -> list[list[object]] | None:
    """The label lists the JSON literals of a ``SELECT_RUNNER_FORMS`` label decode to (none for the first form);
    ``None`` when the label is no such form. Raises ``UnreadableLiteral`` for a literal that is no label list."""
    match = next((found for form in _FORMS if (found := form.fullmatch(text.strip())) is not None), None)
    return None if match is None else [_label_list(literal) for literal in match.groups()]


def select_runner_problem(jobs: dict[object, dict[object, object]], job: dict[object, object]) -> str | None:
    """Why ``job`` cannot read the managed ``select-runner`` outputs, or ``None`` when it can."""
    needs = job.get("needs")
    if SELECT_RUNNER_JOB not in (cast(list[object], needs) if isinstance(needs, list) else [needs]):
        return f"the job's `needs` does not list `{SELECT_RUNNER_JOB}`, so its outputs are empty"
    select_runner = jobs.get(SELECT_RUNNER_JOB)
    if select_runner is None or select_runner.get("uses") != SELECT_RUNNER_USES:
        return f"the workflow's `{SELECT_RUNNER_JOB}` job does not call `{SELECT_RUNNER_USES}`"
    return None


def prefixed(label: str) -> bool:
    """Whether a label opens with label characters neither ``macOS`` nor ``macos-<image>`` starts with
    (``box-${{ x }}``)."""
    prefix = label.split("${{", 1)[0]
    lower = prefix.lower()
    return bool(_LABEL_PREFIX.fullmatch(prefix)) and not ("macos-".startswith(lower) or lower.startswith("macos"))
