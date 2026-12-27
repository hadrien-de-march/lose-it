"""pytest plugin of the revert proof: keep the selected tests, and write every outcome as JSON at the session's end.

``scripts/_revert_proof_run.py`` loads it with ``-p`` from a copy in a temporary folder. pytest is handed whole files;
the plugin keeps the test functions listed (JSON) in ``REVERT_PROOF_SELECTED``, every parametrized case of each, and
writes ``{"exitstatus", "records"}`` to ``REVERT_PROOF_OUTCOMES``. A record is ``{"test", "when", "outcome"}``; a
collection error is recorded with ``when`` = ``"collect"`` under the node id of the file or folder that failed, so the
caller can fail every test of it.

Under pytest-xdist each worker loads the plugin too and selects the same tests; the workers' reports reach the
controller, and only the controller writes the file.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

_RECORDS: list[dict[str, str]] = []


def _env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise pytest.UsageError(f"{name} is unset: the revert proof plugin cannot run without it")
    return value


def _function(nodeid: str) -> str:
    """The node id without its parameters and without the ``@group`` pytest-xdist adds under ``--dist loadgroup``."""
    path, separator, rest = nodeid.partition("::")
    return path + separator + rest.split("[", 1)[0].split("@", 1)[0]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Keep the selected tests; report the rest as deselected."""
    selected = set(json.loads(_env("REVERT_PROOF_SELECTED")))
    keep = [item for item in items if _function(item.nodeid) in selected]
    drop = [item for item in items if _function(item.nodeid) not in selected]
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = keep


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    _RECORDS.append({"test": _function(report.nodeid), "when": str(report.when), "outcome": report.outcome})


def pytest_collectreport(report: pytest.CollectReport) -> None:
    if report.failed:
        _RECORDS.append({"test": report.nodeid, "when": "collect", "outcome": "failed"})


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if hasattr(session.config, "workerinput"):
        return
    payload = {"exitstatus": int(exitstatus), "records": _RECORDS}
    Path(_env("REVERT_PROOF_OUTCOMES")).write_text(json.dumps(payload), encoding="utf-8")
