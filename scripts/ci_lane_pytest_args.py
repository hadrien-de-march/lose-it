"""Reject pytest modes that cannot prove execution and underpriced workers."""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from pathlib import Path, PurePosixPath

NON_EXECUTING = frozenset(
    {
        "--collect-only",
        "--co",
        "--help",
        "-h",
        "--version",
        "--markers",
        "--fixtures",
        "--fixtures-per-test",
        "--last-failed",
        "--lf",
        "--stepwise",
        "--sw",
        "--stepwise-skip",
        "--sw-skip",
        "--stepwise-reset",
        "--sw-reset",
        "--setup-only",
        "--setuponly",
        "--setup-plan",
        "--setupplan",
    }
)


VALUE_OPTIONS = frozenset({
    "-k", "-m", "-n", "-p", "-o", "-c", "-r", "-W", "--numprocesses", "--dist", "--maxprocesses",
    "--max-worker-restart", "--override-ini", "--config-file", "--rootdir", "--confcutdir", "--basetemp",
    "--capture", "--tb", "--color", "--code-highlight", "--show-capture", "--durations", "--durations-min",
    "--maxfail", "--junitxml", "--junit-xml", "--junitprefix", "--junit-prefix", "--verbosity",
    "--pythonwarnings", "--import-mode", "--deselect", "--ignore", "--ignore-glob", "--assert",
    "--log-level", "--log-format", "--log-date-format", "--log-cli-level", "--log-cli-format",
    "--log-cli-date-format", "--log-file", "--log-file-level", "--log-file-format", "--log-file-date-format",
    "--cov", "--cov-report", "--cov-config", "--cov-fail-under", "--cov-context", "--timeout", "--timeout-method",
    "--asyncio-mode", "--asyncio-default-fixture-loop-scope", "--asyncio-default-test-loop-scope",
    "--json-report-file", "--json-report-indent", "--json-report-omit", "--report-log", "--html", "--alluredir",
})
FLAG_OPTIONS = frozenset({
    "-x", "-s", "-l", "--exitfirst", "--disable-warnings", "--disable-pytest-warnings", "--strict-config",
    "--strict-markers", "--strict", "--showlocals", "--no-showlocals", "--full-trace", "--no-header",
    "--no-summary", "--setup-show", "--doctest-modules", "--doctest-continue-on-failure", "--cache-clear",
    "--no-cov", "--cov-append", "--cov-branch", "--json-report", "--self-contained-html",
})


def _pytest_tokens(args: list[str], binary: str) -> list[str]:
    name = Path(binary).name
    if re.fullmatch(r"(?:python|pypy)(?:[0-9]+(?:\.[0-9]+)*)?(?:\.exe)?", name):
        if args[:2] != ["-m", "pytest"]:
            raise ValueError("Python launchers require exactly the '-m pytest' prefix")
        return args[2:]
    if name not in {"pytest", "py.test", "pytest.exe", "py.test.exe"}:
        raise ValueError(f"unsupported pytest binary {binary!r}; use pytest or Python with '-m pytest'")
    return args


def _option(arg: str) -> tuple[str, bool]:
    if arg.startswith("--"):
        name, separator, _ = arg.partition("=")
        return name, bool(separator)
    if len(arg) > 2 and arg[:2] in VALUE_OPTIONS:
        return arg[:2], True
    return arg, False


def _positions(args: list[str]) -> None:
    index = 0
    while index < len(args):
        arg = args[index]
        name, attached = _option(arg)
        if name in VALUE_OPTIONS:
            if not attached:
                if index + 1 >= len(args):
                    raise ValueError(f"pytest option {arg!r} requires a value")
                index += 1
        elif name not in FLAG_OPTIONS and not re.fullmatch(r"-[vq]+", arg):
            raise ValueError(f"unsupported option or positional test selector {arg!r}; declare paths in roots/receipts")
        elif attached:
            raise ValueError(f"pytest flag {name!r} does not take a value")
        index += 1


def validate_pytest_args(args: list[str], cpu: int, binary: str = "pytest") -> None:
    """Arguments execute bodies within budget; roots/receipts alone supply test selectors."""
    tokens = _pytest_tokens(args, binary)
    for index, arg in enumerate(tokens):
        if arg.split("=", 1)[0] in NON_EXECUTING:
            raise ValueError(f"non-full-execution/cache-dependent mode {arg!r}")
        workers = _workers(tokens, index)
        if workers is not None and (not workers.isdigit() or int(workers) > cpu):
            raise ValueError(f"workers {workers!r} exceed explicit cpu={cpu}; use a numeric count within the budget")
    _positions(tokens)


def _workers(args: list[str], index: int) -> str | None:
    arg = args[index]
    if arg in {"-n", "--numprocesses"}:
        return args[index + 1] if index + 1 < len(args) else ""
    if arg.startswith("--numprocesses="):
        return arg.split("=", 1)[1]
    if arg.startswith("-n"):
        return arg[2:].lstrip("=")
    return None


def _marker_args(tokens: list[str]) -> tuple[list[str], str]:
    result: list[str] = []
    marker = ""
    index = 0
    while index < len(tokens):
        arg = tokens[index]
        name, attached = _option(arg)
        width = 2 if name in VALUE_OPTIONS and not attached else 1
        if name == "-m":
            marker = tokens[index + 1] if not attached else arg[2:].removeprefix("=")
        else:
            result.extend(tokens[index:index + width])
        index += width
    return result, marker


def compose_pytest_markers(args: list[str], lane_marker: str, binary: str = "pytest") -> list[str]:
    """Conjoin the effective configured marker with the lane restriction."""
    if not lane_marker:
        return list(args)
    tokens = _pytest_tokens(args, binary)
    prefix = args[:len(args) - len(tokens)]
    remaining, configured = _marker_args(tokens)
    marker = f"({configured}) and ({lane_marker})" if configured else lane_marker
    return [*prefix, *remaining, "-m", marker]


#: Options a partitioned shard may pass: none writes a per-process file, so N concurrent
#: partitions cannot overwrite each other's output. `--basetemp` is rewritten per partition.
PARTITION_SAFE_FLAGS = frozenset({
    "-q", "-qq", "-v", "-vv", "-x", "-s", "-l", "--strict-markers", "--strict-config", "--no-header",
    "--showlocals", "--exitfirst", "--quiet", "--verbose", "--runxfail",
})
#: Options taking one value (separate or `=` form) that names no output file.
PARTITION_SAFE_VALUED = frozenset({
    "-m", "-k", "-W", "-r", "-p", "--tb", "--maxfail", "--durations", "--durations-min", "--color", "--capture",
    "--import-mode", "--basetemp", "--timeout",
})


def refuse_partition_unsafe_args(args: list[str]) -> None:
    """hstack#2745: with N > 1 partitions only ALLOWLISTED options are accepted.

    Concurrent partitions share one command line, so any option that writes a file
    (`--junitxml`, `--cov-report`, `--report-log`, `-o cache_dir=...`, a plugin's own)
    would have N processes write the same path. An allowlist closes that class instead
    of enumerating writers; an option outside it is refused, naming it.
    """
    expect_value = False
    for arg in args:
        if expect_value:
            expect_value = False
            continue
        if arg in PARTITION_SAFE_VALUED:
            expect_value = True
            continue
        if (arg in PARTITION_SAFE_FLAGS or not arg.startswith("-")
                or ("=" in arg and arg.split("=", 1)[0] in PARTITION_SAFE_VALUED)):
            continue
        raise ValueError(
            f"option `{arg}` is not allowed with `partitions` > 1: concurrent partitions share one "
            "command line, so only options that write no per-process file are accepted "
            f"({', '.join(sorted(PARTITION_SAFE_FLAGS | PARTITION_SAFE_VALUED))})")


def validate_partitions(count: object, cpu: object, args: list[str]) -> int:
    """hstack#2745: the ONE partition check, run at sync AND by the standalone executor.

    Each partition is one pytest process under the shard's single CPU admission, so the
    count is bounded by ``cpu``; N > 1 excludes xdist and accepts only partition-safe args.
    """
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError(f"partitions must be a positive integer; got {count!r}")
    if isinstance(cpu, bool) or not isinstance(cpu, int) or count > cpu:
        raise ValueError(f"partitions {count} exceeds cpu {cpu!r}; each partition is one pytest process under "
                         "the shard's single CPU admission")
    if count > 1 and any(arg in ("-n", "--numprocesses") or arg.startswith(("-n", "--numprocesses=")) for arg in args):
        raise ValueError("partitions > 1 cannot be combined with xdist -n; partitions already run the shard's "
                         "files in parallel processes")
    if count > 1:
        refuse_partition_unsafe_args(args)
    return count


@dataclass(frozen=True)
class PartitionMemory:
    """``pytest.partition_memory``: what one plain-pytest partition is planned to weigh, in MiB.

    The defaults are the reference consumer's measurements over 30 partitions of one full run: 504 MiB for a
    partition of one file (interpreter, conftest and application import), and a largest reading of 6.66 MiB
    per file, taken with 20 % headroom and rounded up to 8. ``os_reserve_mib`` is an estimate of what the
    kernel, the runner and the page cache need; it was not measured on its own.
    """

    base_mib: int = 504
    mib_per_file: int = 8
    os_reserve_mib: int = 512


def partition_memory(raw: object) -> PartitionMemory | None:
    """The ONE reading of ``pytest.partition_memory``, run at sync and by the executor.

    ``True`` is the default plan, ``False`` runs every requested partition at once (``None``), and a mapping
    overrides single values of the default.
    """
    if isinstance(raw, bool):
        return PartitionMemory() if raw else None
    names = [item.name for item in fields(PartitionMemory)]
    if not isinstance(raw, dict) or not raw or any(key not in names for key in raw):
        raise ValueError(f"partition_memory must be true, false or a mapping of {', '.join(names)}; got {raw!r}")
    for key, value in raw.items():
        least = 0 if key == "os_reserve_mib" else 1
        if isinstance(value, bool) or not isinstance(value, int) or value < least:
            raise ValueError(f"partition_memory.{key} must be a whole number of MiB >= {least}; got {value!r}")
    return PartitionMemory(**{str(key): int(value) for key, value in raw.items()})


#: The ``pytest.durations`` prefix of per-file seconds COMMITTED in the checkout (hstack#2745).
COMMITTED_PREFIX = "committed:"


def committed_map_and_lane(source: str) -> tuple[str, str]:
    """``(path, lane)`` of ``committed:<path>[#<lane>]``; the lane is empty when the source ends with its path."""
    text = source.removeprefix(COMMITTED_PREFIX)
    if text.endswith(".json"):
        return text, ""
    path, _, lane = text.rpartition("#")
    return path, lane


def declared_duration_source(specification: dict[str, object]) -> str | None:
    """hstack#2745: the ONE reading of ``pytest.durations``, shared by the executor and the planner.

    Only an ABSENT key means byte-size weights. Any present value, ``null`` and falsy ones
    included, must be ``run_snapshot`` or ``committed:<normalized repo-relative .json path>``,
    the latter with ``#<lane>`` behind it to name one lane of a harvested table.
    """
    if "durations" not in specification:
        return None
    source = specification["durations"]
    if source == "run_snapshot":
        return "run_snapshot"
    if isinstance(source, str) and source.startswith(COMMITTED_PREFIX):
        relative, lane = committed_map_and_lane(source)
        pure = PurePosixPath(relative)
        if (relative and pure.suffix == ".json" and not pure.is_absolute() and ".." not in pure.parts
                and pure.as_posix() == relative and "\\" not in relative
                and lane == lane.strip() and not source.endswith("#")):
            return source
    raise ValueError(f"pytest.durations {source!r}: accepts run_snapshot or committed:<normalized repo-relative "
                     ".json path>[#<lane>] only; omit the key for byte-size weights")
