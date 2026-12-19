#!/usr/bin/env python3
"""Publish a pytest lane's failing node ids where ``ci-lane-fail-fast.sh`` reads them.

``scripts/ci-lane-fail-fast.sh`` reads two files and nothing canonical wrote
either, so every lane reported "no failing-check label published" and the
janitor's enumeration (``ci_janitor_lane_evidence.enumerate_failing_ids``) fell
back to Unresolved:

* ``$RUNNER_TEMP/ci-failed-labels``: the CAPPED label, the first
  ``CI_FAILED_LABEL_MAX_IDS`` (default 3) ids joined by a space, then
  ``(+N more)`` when ids were dropped. It goes into a 140-character commit
  status description, so it is lossy by construction; ``pytest_node_id``
  reads the ``(+N more)`` marker as an incomplete list, never as a complete one.
* ``$RUNNER_TEMP/ci-failed-ids-full``: every id, one per line, uncapped. The
  fail-fast republishes it on the check-run channel the janitor prefers.

Ported from the reference consumer's ``ci-publish-pytest-failed-labels.sh``
(QTP a8a4955156, #12134), with two changes:

1. **JUnit XML is read as well as the terminal output** (``--junit`` /
   ``--output``). The donor greps the ``FAILED``/``ERROR`` short-summary lines
   and cuts the id at the first space, which truncates a parameter id that
   holds a space. The text reader here splits with ``pytest_node_id.fields``,
   which is bracket-aware.
2. **Nothing written is never confused with no failures.** The donor wrote
   nothing on every miss, so a lane that died before its summary and a lane
   whose output held no failing test looked the same to the reader. Here:

   * a COMPLETE result with no failing test publishes an EMPTY label and an
     empty id list (the fail-fast then says "lane published an EMPTY label");
   * an input that is missing, unparsable or INCOMPLETE (no final pytest
     summary line, or a final count of failed and errored outcomes that differs
     from the number of ``FAILED``/``ERROR`` short-summary entries, as under
     ``-rf`` alone) publishes NOTHING, removes any stale file, names the cause on stderr and
     exits 2, so the fail-fast says "no failing-check label published".

   A write failure exits 1 and leaves neither file. Run it as its own
   ``if: failure()`` step before the fail-fast step: a non-zero exit here keeps
   ``failure()`` true, so the fail-fast still runs.

Usage:
  ci_publish_pytest_failed_labels.py [--junit FILE]... [--output FILE]...
                                     [--rootdir DIR] [--out-dir DIR]

``--rootdir`` (default: the current directory) is where the JUnit class names
are resolved back to test files: JUnit records ``tests.test_x.TestC`` and the
node id is ``tests/test_x.py::TestC``. ``--out-dir`` defaults to ``$RUNNER_TEMP``.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import xml.etree.ElementTree as ElementTree
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pytest_node_id import fields  # noqa: E402

LABEL_FILE = "ci-failed-labels"
FULL_IDS_FILE = "ci-failed-ids-full"
MAX_IDS_ENV = "CI_FAILED_LABEL_MAX_IDS"
DEFAULT_MAX_IDS = 3
EXIT_WRITE_FAILED = 1
EXIT_BAD_INPUT = 2
ANNOTATION_TITLE = "failing-test label not published"

#: A short-summary line: ``FAILED tests/x.py::t[a b] - AssertionError``.
_SUMMARY_LINE = re.compile(r"^(?:FAILED|ERROR) (?P<rest>\S.*)$")
#: The final pytest line, with or without ``-q``: ``== 1 failed, 2 passed in 0.31s ==``.
_FINAL_LINE = re.compile(r"^=*\s*(?P<counts>no tests ran|\d+ [a-z]+(?:, \d+ [a-z]+)*) in \d+(?:\.\d+)?s\b.*$")
_FAILING_COUNT = re.compile(r"\b(\d+) (?:failed|errors?)\b")
#: Colour codes, present when a lane runs pytest with --color=yes.
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_NODE_ID = re.compile(r"^[A-Za-z0-9_./+-]+\.py(?:::.*)?$", re.DOTALL)


class InputError(Exception):
    """An input that cannot give a complete list of failing ids, with its cause."""


@dataclass(frozen=True)
class Published:
    """What was written: the capped label and every id."""

    label: str
    ids: tuple[str, ...]


def _resolve_case(parts: list[str], rootdir: Path, source: Path) -> str:
    """The node id of a JUnit case whose dotted address is *parts* (class name parts, then the name)."""
    matches = [k for k in range(len(parts), 0, -1) if (rootdir / ("/".join(parts[:k]) + ".py")).is_file()]
    if len(matches) != 1:
        found = "no" if not matches else f"{len(matches)}"
        raise InputError(
            f"{source}: the failing case {'.'.join(parts)!r} resolves to {found} test file(s) under "
            f"--rootdir {rootdir}; pass the directory pytest ran from"
        )
    k = matches[0]
    return "/".join(parts[:k]) + ".py" + "".join(f"::{part}" for part in parts[k:])


def _case_parts(classname: str, name: str) -> list[str]:
    """The dotted address of a JUnit case.

    pytest writes a collection error for ``tests/test_x.py`` as ``classname=""`` and ``name="tests.test_x"``:
    the module path rides in *name*, dots for separators. Split it so ``_resolve_case`` maps it to the file.
    A parametrised name (``[``) is a test id, never a module path, and stays whole.
    """
    if classname:
        return [*classname.split("."), name]
    return [name] if "[" in name else name.split(".")


def junit_ids(path: Path, rootdir: Path) -> list[str]:
    """Failing node ids of one JUnit report, in report order; raises ``InputError`` if unreadable."""
    try:
        root = ElementTree.parse(path).getroot()
    except (OSError, ElementTree.ParseError) as exc:
        raise InputError(f"{path}: not a readable JUnit XML report ({exc})") from exc
    if root.tag not in ("testsuites", "testsuite"):
        raise InputError(f"{path}: root element is <{root.tag}>, expected <testsuites> or <testsuite>")
    ids: list[str] = []
    for case in root.iter("testcase"):
        if not any(child.tag in ("failure", "error") for child in case):
            continue
        name = case.get("name", "")
        if not name:
            raise InputError(f"{path}: a failing <testcase> has no name attribute")
        classname = case.get("classname", "")
        ids.append(_resolve_case(_case_parts(classname, name), rootdir, path))
    return ids


def _summary_id(rest: str, line: str, path: Path) -> str:
    scanned = fields(rest)
    if not scanned or not _NODE_ID.match(scanned[0]):
        raise InputError(f"{path}: the summary line {line!r} does not start with a pytest node id")
    return scanned[0]


def output_ids(path: Path) -> list[str]:
    """Failing node ids of one pytest terminal output; raises ``InputError`` unless the run finished."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise InputError(f"{path}: pytest output is not readable ({exc})") from exc
    lines = _ANSI.sub("", text).splitlines()
    ids = [_summary_id(m.group("rest"), line, path) for line in lines if (m := _SUMMARY_LINE.match(line))]
    finals = [match for line in lines if (match := _FINAL_LINE.match(line.strip()))]
    if not finals:
        raise InputError(
            f"{path}: no final pytest summary line (e.g. '1 failed, 2 passed in 0.31s'); the run did not "
            f"finish (crash, OOM, cancel), so an absence of FAILED lines proves nothing"
        )
    failing = sum(int(count) for count in _FAILING_COUNT.findall(finals[-1].group("counts")))
    # Compare outcomes, not distinct ids: one test can fail in its call and error in its teardown,
    # which pytest counts as "1 failed, 1 error" and lists as two short-summary entries for one id.
    if failing != len(ids):
        raise InputError(
            f"{path}: the summary counts {failing} failed/error test(s) but {len(ids)} 'FAILED '/'ERROR ' "
            f"short-summary line(s) name them, so the id list would be incomplete; run pytest with -rfE or -ra"
        )
    return ids


def max_ids_from_env(environ: dict[str, str]) -> int:
    """The label cap from ``CI_FAILED_LABEL_MAX_IDS``; raises ``InputError`` unless a positive integer."""
    raw = environ.get(MAX_IDS_ENV, str(DEFAULT_MAX_IDS))
    if not re.fullmatch(r"[0-9]+", raw) or int(raw) < 1:
        raise InputError(f"{MAX_IDS_ENV} must be a positive integer, got {raw!r}")
    return int(raw)


def build(ids: Sequence[str], max_ids: int) -> Published:
    """Deduplicate *ids* in order and cap the label at *max_ids*, marking what was dropped."""
    unique = tuple(dict.fromkeys(ids))
    label = " ".join(unique[:max_ids])
    if len(unique) > max_ids:
        label = f"{label} (+{len(unique) - max_ids} more)"
    return Published(label=label, ids=unique)


def collect(junit: Sequence[Path], output: Sequence[Path], rootdir: Path) -> list[str]:
    """Every failing id across all inputs, in argument order."""
    if not junit and not output:
        raise InputError("no input given: pass at least one --junit or --output file")
    ids: list[str] = []
    for path in junit:
        ids.extend(junit_ids(path, rootdir))
    for path in output:
        ids.extend(output_ids(path))
    return ids


def write(out_dir: Path, published: Published) -> None:
    """Write both files atomically; on any failure neither is left behind."""
    contents = {LABEL_FILE: published.label, FULL_IDS_FILE: "".join(f"{i}\n" for i in published.ids)}
    try:
        for name, text in contents.items():
            staging = out_dir / f".{name}.tmp"
            staging.write_text(text, encoding="utf-8")
            os.replace(staging, out_dir / name)
    except OSError:
        clear(out_dir)
        raise


def clear(out_dir: Path) -> None:
    """Remove both published files and their staging copies, so a stale label is never read."""
    for name in (LABEL_FILE, FULL_IDS_FILE):
        for target in (out_dir / name, out_dir / f".{name}.tmp"):
            target.unlink(missing_ok=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--junit", action="append", type=Path, default=[], help="a pytest JUnit XML report")
    parser.add_argument("--output", action="append", type=Path, default=[], help="a pytest terminal output file")
    parser.add_argument("--rootdir", type=Path, default=Path.cwd(), help="where pytest ran (default: cwd)")
    parser.add_argument("--out-dir", type=Path, default=None, help="where to publish (default: $RUNNER_TEMP)")
    return parser


def _fail(message: str, code: int) -> int:
    print(f"::error title={ANNOTATION_TITLE}::{message}", file=sys.stderr)
    return code


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    out_value = args.out_dir or (Path(os.environ["RUNNER_TEMP"]) if os.environ.get("RUNNER_TEMP") else None)
    if out_value is None or not out_value.is_dir():
        message = f"no publish directory: --out-dir or RUNNER_TEMP must name a directory, got {out_value}"
        return _fail(message, EXIT_BAD_INPUT)
    clear(out_value)
    try:
        published = build(collect(args.junit, args.output, args.rootdir), max_ids_from_env(dict(os.environ)))
    except InputError as exc:
        return _fail(f"{exc}; nothing published, so the fail-fast names the lane only", EXIT_BAD_INPUT)
    try:
        write(out_value, published)
    except OSError as exc:
        return _fail(f"could not write {out_value}/{LABEL_FILE} or {FULL_IDS_FILE}: {exc}", EXIT_WRITE_FAILED)
    shown = repr(published.label) if published.label else "an EMPTY label (no failing test)"
    print(f"ci_publish_pytest_failed_labels: published {shown} and {len(published.ids)} uncapped id(s) to {out_value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
