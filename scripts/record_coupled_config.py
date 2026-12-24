"""Read ``quality.record_coupled_tests`` of ``.hstack.yaml``: which guard tests a changed record file owes.

A record-coupled guard test compares a COMMITTED RECORD or a tree census with files that are mostly not Python
(templates, rendered JSON, compose files, workflow text). ``scripts/record_coupled_tests.py`` runs, inside the
``quality`` job, the guards whose inputs a pull request changes. The block:

    quality:
      record_coupled_tests:
        python: .venv-ci/bin/python     # interpreter that has pytest, relative to ``workdir`` (this default)
        workdir: .                      # the directory pytest runs from (this default)
        pytest_args: []                 # `-m` and `-k` only, each with its expression, e.g. ["-m", "not db"]
        couplings:                      # default []: nothing is ever run
          - tests: [tests/test_surface.py]          # a test file, or ``file.py::Class::test_name``
            inputs: [docker-compose.yml, deploy/]   # see the path grammar below
            exclude: ["deploy/**/*.py"]             # optional, same grammar
            record: tests/surface.json              # optional JSON record; it is an input too
            record_keys: {launch_scripts: ""}       # optional: record key -> prefix making its names repo-relative

Path grammar, always repo-relative: an exact path; ``dir/`` for everything under a directory; ``*`` for any text
within one path segment; ``**`` for any text, ``**/`` for any number of directories, none included.

``hstack.record_coupled_knobs`` validates the same block when hstack loads the config;
``tests/test_record_coupled_knobs.py`` feeds both parsers the same inputs and requires the same verdicts.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from function_size_cap_config import KnobError, _safe_load  # noqa: E402 — sys.path bootstrap must precede the import

KEY = "quality.record_coupled_tests"
BLOCK_KEYS = ("python", "workdir", "pytest_args", "couplings")
COUPLING_KEYS = ("tests", "inputs", "exclude", "record", "record_keys")
DEFAULT_PYTHON = ".venv-ci/bin/python"
#: Distinct guard test files one repository may declare. ``quality`` is a short static job: this bounds what a pull
#: request touching every record can add to it. A longer list belongs in a pytest lane.
MAX_GUARD_FILES = 12
#: The only pytest options a repository may add, each with one expression: they narrow the declared tests and can never
#: name another file, as a path or an ``@file`` of arguments would, past ``MAX_GUARD_FILES``.
PYTEST_OPTIONS = ("-m", "-k")
TEST_NODE = re.compile(r"(?P<file>[^:\s]+\.py)(?:::[A-Za-z_]\w*)*")


@dataclass(frozen=True)
class Coupling:
    """Guard tests, and the files whose change selects them."""

    tests: tuple[str, ...]
    inputs: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    record: str | None = None
    record_keys: tuple[tuple[str, str], ...] = ()

    @property
    def test_files(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(test.partition("::")[0] for test in self.tests))


@dataclass(frozen=True)
class RecordCoupledPolicy:
    """The validated block; the default declares no coupling, so nothing runs."""

    python: str = DEFAULT_PYTHON
    workdir: str = "."
    pytest_args: tuple[str, ...] = ()
    couplings: tuple[Coupling, ...] = ()


def repo_path(value: object) -> bool:
    """A repo-relative path or pattern: not absolute, no empty, ``.`` or ``..`` segment, no stray whitespace."""
    if not isinstance(value, str) or not value or value != value.strip() or value.startswith(("/", "-")):
        return False
    if "\n" in value or "\x00" in value:
        return False
    body = value[:-1] if value.endswith("/") else value
    return all(part not in ("", ".", "..") for part in body.split("/"))


def _strings(value: object, where: str, *, empty_ok: bool) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value) or not (value or empty_ok):
        raise KnobError(f"{where} must be a {'' if empty_ok else 'non-empty '}list of strings; got {value!r}")
    return tuple(str(item) for item in value)


def _pytest_args(value: object, where: str) -> tuple[str, ...]:
    args = _strings(value, where, empty_ok=True)
    options, expressions = args[::2], args[1::2]
    if (len(options) != len(expressions) or len(set(options)) != len(options)
            or any(option not in PYTEST_OPTIONS for option in options)
            or any(not text.strip() or text.startswith(("-", "@")) for text in expressions)):
        raise KnobError(
            f"{where} may hold only {' and '.join(PYTEST_OPTIONS)}, each once and followed by its expression, so "
            f"pytest collects the declared tests alone; got {list(args)!r}"
        )
    return args


def _paths(value: object, where: str) -> tuple[str, ...]:
    paths = _strings(value, where, empty_ok=True)
    for item in paths:
        if not repo_path(item):
            raise KnobError(f"{where} entry {item!r} must be a repo-relative path, `dir/` or a `*` pattern")
    return paths


def _tests(value: object, where: str, workdir: str) -> tuple[str, ...]:
    tests = _strings(value, where, empty_ok=False)
    for item in tests:
        node = TEST_NODE.fullmatch(item)
        if node is None or not repo_path(node["file"]) or "*" in item:
            raise KnobError(f"{where} entry {item!r} must be a repo-relative `test_file.py` or `test_file.py::name`")
        if workdir != "." and not item.startswith(f"{workdir}/"):
            raise KnobError(f"{where} entry {item!r} is outside `workdir` {workdir!r}, where pytest runs")
    return tests


def _record(item: Mapping[object, object], where: str) -> tuple[str | None, tuple[tuple[str, str], ...]]:
    record, keys = item.get("record"), item.get("record_keys", {})
    if record is not None and (not repo_path(record) or "*" in str(record) or str(record).endswith("/")):
        raise KnobError(f"{where}: `record` must be the repo-relative path of one file; got {record!r}")
    if not isinstance(keys, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in keys.items()):
        raise KnobError(f"{where}: `record_keys` must map record keys to path prefixes; got {keys!r}")
    if keys and not str(record or "").endswith(".json"):
        raise KnobError(f"{where}: `record_keys` needs a `record` ending in .json; got {record!r}")
    return (None if record is None else str(record)), tuple((str(k), str(v)) for k, v in keys.items())


def _coupling(item: object, where: str, workdir: str) -> Coupling:
    if not isinstance(item, dict) or any(key not in COUPLING_KEYS for key in item):
        raise KnobError(f"{where} must be a mapping with only the keys {', '.join(COUPLING_KEYS)}; got {item!r}")
    record, record_keys = _record(item, where)
    coupling = Coupling(
        tests=_tests(item.get("tests"), f"{where}: `tests`", workdir),
        inputs=_paths(item.get("inputs", []), f"{where}: `inputs`"),
        exclude=_paths(item.get("exclude", []), f"{where}: `exclude`"),
        record=record,
        record_keys=record_keys,
    )
    if not coupling.inputs and record is None:
        raise KnobError(f"{where} declares neither `inputs` nor `record`, so no change could ever select its tests")
    return coupling


def _couplings(value: object, where: str, workdir: str) -> tuple[Coupling, ...]:
    if not isinstance(value, list):
        raise KnobError(f"{where}.couplings must be a list; got {value!r}")
    couplings = tuple(_coupling(item, f"{where}.couplings[{i}]", workdir) for i, item in enumerate(value))
    files = {name for coupling in couplings for name in coupling.test_files}
    if len(files) > MAX_GUARD_FILES:
        raise KnobError(f"{where} declares {len(files)} guard test files, over the {MAX_GUARD_FILES} the quality job "
                        "may run; move the slower ones to a pytest lane")
    return couplings


def _location(block: Mapping[object, object], where: str) -> tuple[str, str]:
    """``(python, workdir)``. ``python`` may be absolute or a path below ``workdir``."""
    python, workdir = block.get("python", DEFAULT_PYTHON), block.get("workdir", ".")
    if not isinstance(python, str) or not repo_path(python.removeprefix("/")) or python.endswith("/"):
        raise KnobError(f"{where}.python must be the path of an interpreter; got {python!r}")
    if workdir != "." and (not repo_path(workdir) or str(workdir).endswith("/") or "*" in str(workdir)):
        raise KnobError(f"{where}.workdir must be `.` or a repo-relative directory with no final `/`; got {workdir!r}")
    return python, str(workdir)


def policy_from_config_text(config_text: str, source: str) -> RecordCoupledPolicy:
    """The policy ``config_text`` declares; no config, no ``quality`` block or no key means the default."""
    raw = _safe_load(config_text, source) if config_text.strip() else None
    quality = raw.get("quality") if isinstance(raw, dict) else None
    block = quality.get("record_coupled_tests") if isinstance(quality, dict) else None
    if block is None:
        return RecordCoupledPolicy()
    where = f"{source}: {KEY}"
    if not isinstance(block, dict) or any(key not in BLOCK_KEYS for key in block):
        raise KnobError(f"{where} must be a mapping with only the keys {', '.join(BLOCK_KEYS)}; got {block!r}")
    python, workdir = _location(block, where)
    return RecordCoupledPolicy(
        python,
        workdir,
        _pytest_args(block.get("pytest_args", []), f"{where}.pytest_args"),
        _couplings(block.get("couplings", []), where, workdir),
    )
