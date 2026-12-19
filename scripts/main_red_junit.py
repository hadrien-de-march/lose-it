#!/usr/bin/env python3
"""Turn one probe's JUnit XML into a verdict, refusing to read an exit code as evidence.

The probe command is the consumer's (``main_ci.red_attribution.pytest_command``)
and may be a wrapper that prepares an environment before pytest runs. Its exit
code alone cannot tell "the tests failed" from "dependency setup exited 1
before any test ran", and reading the second as the first names the wrong
commit. So a verdict needs the structured result: every requested node id must
appear as an executed test case, a FAILED needs a recorded test failure, and a
PASSED needs every requested case passed. Anything else is UNRUNNABLE, named.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ElementTree
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_red_attribution import ProbeResult  # noqa: E402

PYTEST_EXIT_PASSED = 0
PYTEST_EXIT_TESTS_FAILED = 1


def _case_key(classname: str, name: str) -> str:
    return f"{classname}.{name}" if classname else name


def node_key(node_id: str) -> str:
    """A pytest node id in JUnit's ``classname.name`` shape (``a/b.py::C::t[x]`` -> ``a.b.C.t[x]``).

    Only the STRUCTURAL part is converted: a parameter id (``[foo::bar baz]``)
    is opaque, and pytest writes it into the report verbatim.
    """
    bracket = node_id.find("[")
    structural, params = (node_id, "") if bracket < 0 else (node_id[:bracket], node_id[bracket:])
    path, _, rest = structural.partition("::")
    module = path[:-3] if path.endswith(".py") else path
    return ".".join([module.replace("/", "."), *rest.split("::")]) + params


def _outcomes(xml_path: Path) -> dict[str, str]:
    """``{case key: passed|failed|error|skipped}`` for every test case in the report."""
    outcomes: dict[str, str] = {}
    for case in ElementTree.parse(xml_path).getroot().iter("testcase"):
        tags = {child.tag for child in case}
        outcome = next((tag for tag in ("error", "failure", "skipped") if tag in tags), "passed")
        outcomes[_case_key(case.get("classname", ""), case.get("name", ""))] = outcome.replace("failure", "failed")
    return outcomes


def junit_verdict(xml_path: Path, node_ids: Sequence[str], exit_code: int) -> tuple[ProbeResult, str]:
    """The probe verdict and its NAMED cause, from the report and the exit code together."""
    if not xml_path.is_file():
        return ProbeResult.UNRUNNABLE, f"no JUnit report was written (exit {exit_code}): pytest never ran the tests"
    try:
        outcomes = _outcomes(xml_path)
    except ElementTree.ParseError as exc:
        return ProbeResult.UNRUNNABLE, f"the JUnit report is unreadable ({exc})"
    wanted = {node_id: outcomes.get(node_key(node_id)) for node_id in node_ids}
    missing = sorted(node_id for node_id, outcome in wanted.items() if outcome is None)
    if missing:
        return ProbeResult.UNRUNNABLE, f"the report does not contain the requested test(s) {missing}"
    seen = set(wanted.values())
    if seen & {"error", "skipped"}:
        return ProbeResult.UNRUNNABLE, f"a requested test errored or was skipped ({sorted(seen)})"
    if "failed" in seen and exit_code == PYTEST_EXIT_TESTS_FAILED:
        return ProbeResult.FAILED, "the reported node id(s) failed in their test call"
    if seen == {"passed"} and exit_code == PYTEST_EXIT_PASSED:
        return ProbeResult.PASSED, "every reported node id passed"
    return ProbeResult.UNRUNNABLE, f"exit {exit_code} disagrees with the report's outcomes {sorted(seen)}"


__all__ = ["junit_verdict", "node_key"]
