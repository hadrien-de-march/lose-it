"""Part of ``runner_launchagent``: the ownership passes of ``runner-maintain.sh``, one process for a whole pass.

A maintenance action must prove that nothing else owns the runner: no LaunchAgent plist, and no service launchd still
holds. The shell started this helper once per plist and an interpreter once per loaded service; on a loaded Mac each
start costs seconds, and part of the proof runs while the Listener is frozen. ``verify-identities`` and
``verify-loaded`` answer for a whole list instead: one row per entry, in order, written as soon as it is known. The
shell counts the rows, so a pass that dies or answers short is a refusal, never a silent "no other owner".

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import io
import os
import re
import shlex
import subprocess
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs

# launchd's own answer that a domain has no such service. Deliberately not a bare "not found", which would also match
# "launchctl: command not found". The same expression as ``launchctl_says_absent`` in runner-maintain.sh.
_NO_SUCH_SERVICE = re.compile(r"could not find service|service.*not found|no such process", re.IGNORECASE)
# ``launchctl print`` calls in flight. They only wait on launchd, so this shortens the pass without adding calls.
_PRINTS_AT_ONCE = 8
_FIELD_END = "\x1f"
_LIST_HEADER = b"PID\tStatus\tLabel"
# What the OS answers for a path that leads nowhere. Any other error leaves open where the path leads.
_LEADS_NOWHERE = frozenset({errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG})


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


class _SnapshotUnreadable(Exception):
    """The snapshot does not say what runs; ownership is UNKNOWN (exit 1)."""


class _Shown(NamedTuple):
    """What launchd printed for one label: the last return code, and one ``<domain> rc=<n>`` per domain asked."""

    label: str
    rc: int
    answers: str
    stdout: bytes
    stderr: str
    absent: bool
    gui_asked: bool


def _snapshot_fields(lines: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    """Every ``program`` and ``working directory`` value, and the job's properties."""
    values: dict[str, list[str]] = {"program": [], "working directory": []}
    properties: list[str] = []
    for raw_line in lines:
        line = raw_line.strip()
        prefix = "properties ="
        if line == prefix or line.startswith(f"{prefix} "):
            properties.extend(item.strip().lower() for item in line[len(prefix):].split("|") if item.strip())
        for key, observed in values.items():
            prefix = f"{key} ="
            if line == prefix or line.startswith(f"{prefix} "):
                observed.append(line[len(prefix):].strip())
    return values, properties


def _canonical_field(values: dict[str, list[str]], key: str) -> Path:
    observed = values[key]
    if len(observed) != 1 or not observed[0]:
        raise _SnapshotUnreadable(
            f"launchctl snapshot must contain exactly one non-empty {key!r} field; observed {observed!r}"
        )
    value = observed[0]
    if value[0] in {'"', "'"}:
        if len(value) < 2 or value[-1] != value[0]:
            raise _SnapshotUnreadable(f"launchctl snapshot has malformed quoted {key}: {value!r}")
        value = value[1:-1]
    path = Path(value)
    if not path.is_absolute():
        raise _SnapshotUnreadable(f"launchctl snapshot has non-absolute {key}: {value!r}")
    try:
        return path.resolve(strict=True)
    except OSError as exc:
        raise _SnapshotUnreadable(f"launchctl snapshot {key} cannot be resolved: {value!r}: {exc}") from exc


def _job_arguments(lines: list[str]) -> list[str]:
    """The entries of the job's ``arguments = { ... }`` block."""
    collected: list[str] = []
    inside = False
    for raw_line in lines:
        line = raw_line.strip()
        if not inside:
            inside = line == "arguments = {"
        elif line == "}":
            return collected
        else:
            collected.append(line)
    return collected


def _names_path(text: str, root: Path) -> bool:
    """Whether ``text`` names ``root`` as a path component, never as a mere prefix."""
    needle = str(root)
    offset = 0
    while True:
        index = text.find(needle, offset)
        if index < 0:
            return False
        end = index + len(needle)
        before_ok = index == 0 or text[index - 1] in " \t\r\n=\"'([{|"
        after_ok = end == len(text) or text[end] in "/ \t\r\n\"')]}|,;"
        if before_ok and after_ok:
            return True
        offset = index + 1


def _is_unrelated(observed: list[str], managed_root: Path) -> bool:
    """Whether a job neither names nor resolves into the managed pool and is not shaped like a runner service.

    Judged from the program, arguments and working directory ONLY: a job may keep its logs or environment values under
    the runner root without running a runner. Resolving the values catches a symlink alias from outside the pool; the
    arguments catch a wrapper that is handed the runner. A path that cannot be followed (no permission, a symlink
    loop) leaves the job unknown, unless another value already ties it to a runner.
    """
    unread = ""
    if _names_path("\n".join(observed), managed_root):
        return False
    for raw_value in observed:
        value = raw_value
        if value and value[0] in {'"', "'"} and len(value) >= 2 and value[-1] == value[0]:
            value = value[1:-1]
        path = Path(value)
        if path.name == "runsvc.sh":
            return False
        if not path.is_absolute():
            continue
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:  # RuntimeError: a symlink loop before Python 3.13
            if getattr(exc, "errno", None) not in _LEADS_NOWHERE:
                unread = unread or f"launchctl snapshot names a path that cannot be followed: {value!r}: {exc}"
            continue
        if resolved == managed_root or managed_root in resolved.parents:
            return False
    if unread:
        raise _SnapshotUnreadable(unread)
    return True


def _foreign_service(program: Path, working_directory: Path, expected_program: Path) -> str:
    """Why the job is another runner's service, or "" when that is not proven.

    A foreign directory whose ``runsvc.sh`` links back to THIS runner's executable runs this runner: that is ambiguous,
    not foreign, as in ``_service_identity`` (hstack#1457).
    """
    try:
        foreign_program = (working_directory / "runsvc.sh").resolve(strict=True)
    except OSError as exc:
        raise _SnapshotUnreadable(
            "retained launchd service has an unverifiable foreign working directory: "
            f"working_directory={working_directory}: {exc}"
        ) from exc
    if program != foreign_program or program == expected_program:
        return ""
    return f"retained launchd service is proven foreign: program={program}, working_directory={working_directory}"


def _snapshot_identity(
    text: str, runner_root: Path, managed_root: Path, *, require_keepalive: bool, allow_unrelated: bool
) -> tuple[int, str]:
    """Exit code and message for one snapshot: 0 owns this runner, 2 ambiguous, 3 foreign, 4 not persistent,
    5 unrelated (only with ``allow_unrelated``)."""
    runner_root = runner_root.resolve(strict=True)
    managed_root = managed_root.resolve(strict=True)
    lines = text.splitlines()
    values, properties = _snapshot_fields(lines)
    if allow_unrelated:
        observed = [*values["program"], *values["working directory"], *_job_arguments(lines)]
        if _is_unrelated(observed, managed_root):
            return 5, ""
    program = _canonical_field(values, "program")
    working_directory = _canonical_field(values, "working directory")
    expected_program = (runner_root / "runsvc.sh").resolve(strict=True)
    if program != expected_program or working_directory != runner_root:
        foreign = "" if working_directory == runner_root else _foreign_service(
            program, working_directory, expected_program)
        return (3, foreign) if foreign else (2, (
            "retained launchd service identity is ambiguous for selected runner: "
            f"program={program}, expected_program={expected_program}, "
            f"working_directory={working_directory}, expected_working_directory={runner_root}"))
    if require_keepalive and "keepalive" not in properties:
        return 4, f"retained launchd service is not persistent: properties={properties!r}, expected keepalive"
    return 0, ""


def _judge_snapshot(
    raw: bytes, source: str, args: argparse.Namespace, *, require_keepalive: bool, allow_unrelated: bool
) -> tuple[int, str]:
    """``_snapshot_identity``, with everything that stops it reported as exit 1: ownership UNKNOWN."""
    try:
        return _snapshot_identity(raw.decode("utf-8"), args.runner_root, args.managed_root,
                                  require_keepalive=require_keepalive, allow_unrelated=allow_unrelated)
    except UnicodeError as exc:
        return 1, f"cannot read launchctl service snapshot {source}: {exc}"
    except _SnapshotUnreadable as exc:
        return 1, str(exc)
    except (OSError, RuntimeError, ValueError):
        return 1, traceback.format_exc()


def _launchctl(*arguments: str) -> tuple[int, bytes, str]:
    """Return code as a shell gives it, stdout, stderr."""
    try:
        result = subprocess.run([_seam()._LAUNCHCTL_BIN, *arguments], check=False, capture_output=True)
    except (OSError, ValueError) as exc:
        return 127, b"", f"launchctl {' '.join(arguments)} could not run: {exc}"
    rc = result.returncode if result.returncode >= 0 else 128 - result.returncode
    return rc, result.stdout, result.stderr.decode("utf-8", "replace")


def _show(entry: str) -> _Shown:
    """Print one ``<domain>[,<domain>] <label>`` entry from the first domain that shows it."""
    domains, _, label = entry.partition(" ")
    answers: list[str] = []
    rc, stdout, stderr = 1, b"", ""
    for domain in domains.split(","):
        target = f"{domain}/{os.geteuid()}"
        rc, stdout, stderr = _launchctl("print", f"{target}/{label}")
        answers.append(f"{target} rc={rc}")
        if rc == 0 or not _NO_SUCH_SERVICE.search(stderr):
            break
    absent = rc != 0 and _NO_SUCH_SERVICE.search(stderr) is not None
    return _Shown(label, rc, ", ".join(answers), stdout, stderr, absent, domains != "user")


def _judge_absent(shown: _Shown) -> tuple[str, str, str]:
    """No domain shows the label: it ended if a fresh list no longer holds it, else nobody can say whose it is.

    Compared as bytes: a decoded copy of a label that is not UTF-8 would differ from the entry and read as ended.
    """
    if not shown.gui_asked:
        return "none", shown.answers, ""
    rc, listed, stderr = _launchctl("list")
    if rc != 0:
        return "list-failed", str(rc), stderr
    if os.fsencode(shown.label) in {row.split(b"\t", 2)[-1] for row in listed.split(b"\n") if row != _LIST_HEADER}:
        return "listed", shown.answers, ""
    return "ended", shown.answers, ""


def _is_gone(folder: str) -> bool:
    """Whether the OS says ``folder`` does not exist; a folder that cannot be read is not gone."""
    try:
        os.stat(folder)
    except OSError as exc:
        return exc.errno in _LEADS_NOWHERE
    return False


def _way_out_of_a_deleted_folder(shown: _Shown) -> str:
    """The exact commands for a job still loaded although its folder is gone, or "" for any other unknown job.

    launchd keeps the path it loaded a job from, whatever that file holds since: moving it waits for a look at it.
    """
    lines = [line.strip() for line in shown.stdout.decode("utf-8", "replace").splitlines()]
    values, _ = _snapshot_fields(lines)
    folders = [*values["working directory"], *(os.path.dirname(program) for program in values["program"])]
    gone = [folder for folder in folders if os.path.isabs(folder) and _is_gone(folder)]
    if not gone:
        return ""
    service = shown.answers.rpartition(", ")[2].partition(" ")[0] + f"/{shown.label}"
    launch_file = next((line[len("path = "):] for line in lines if line.startswith("path = /")), "")
    file = shlex.quote(launch_file)
    keep = (f"\nIts launch file was {file}, which may belong to another job by now. Only if `plutil -p {file}` still "
            "shows this label and that folder, keep it as a copy launchd does not load (-n overwrites none): "
            f"mv -n {file} {shlex.quote(launch_file + '.retired')}") if launch_file else ""
    return (f"\nthe folder {gone[0]} of loaded job {shown.label} no longer exists. If the job is retired, unload it "
            f"and start the maintenance again. To unload it: launchctl bootout {shlex.quote(service)}{keep}")


def _judge_shown(shown: _Shown, args: argparse.Namespace) -> tuple[str, str, str]:
    """The verdict on one label, the domains asked, and the diagnostic behind it."""
    if shown.absent:
        return _judge_absent(shown)
    if shown.rc != 0:
        return "uninspected", shown.answers, shown.stderr
    code, message = _judge_snapshot(
        shown.stdout, shown.label, args, require_keepalive=False, allow_unrelated=True)
    if code == 1:
        message += _way_out_of_a_deleted_folder(shown)
    return str(code), shown.answers, message


def _judge_plist(plist: str, runner_root: Path) -> tuple[str, str, str]:
    """What ``verify-identity`` answers for one plist: exit code, stdout, stderr."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            code = _seam().main(["verify-identity", "--plist", plist, "--runner-root", str(runner_root)])
        except Exception:  # one unreadable plist is one refused answer, as when it had its own process
            traceback.print_exc()
            code = 1
    return str(code), stdout.getvalue(), stderr.getvalue()


def _emit(number: int, answer: tuple[str, str, str]) -> None:
    """Write one row: number, verdict and two texts, escaped for the shell's ``printf %b``."""
    fields = [str(number)]
    for text in answer:
        escaped = text.rstrip("\n").replace("\0", "").replace("\\", "\\\\").replace("\n", "\\n")
        fields.append(escaped.replace(_FIELD_END, "\\037"))
    sys.stdout.buffer.write((_FIELD_END.join(fields) + "\n").encode("utf-8", "surrogateescape"))
    sys.stdout.buffer.flush()


def _entries(path: Path) -> list[str]:
    """The non-empty lines of ``path``, split at newlines only, as the shell reads them."""
    return [os.fsdecode(line) for line in path.read_bytes().split(b"\n") if line]


def _run_verify_identities(args: argparse.Namespace) -> int:
    for number, plist in enumerate(_entries(args.entries), 1):
        _emit(number, _judge_plist(plist, args.runner_root))
    return 0


def _run_verify_loaded(args: argparse.Namespace) -> int:
    with ThreadPoolExecutor(_PRINTS_AT_ONCE) as pool:
        for number, shown in enumerate(pool.map(_show, _entries(args.entries)), 1):
            _emit(number, _judge_shown(shown, args))
    return 0


def _run_verify_snapshot(args: argparse.Namespace) -> int:
    code, message = _judge_snapshot(args.snapshot.read_bytes(), str(args.snapshot), args,
                                    require_keepalive=args.require_keepalive, allow_unrelated=False)
    if message:
        print(message, file=sys.stderr)
    return code


def _add_pass_parsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    for command in ("verify-identities", "verify-loaded", "verify-snapshot"):
        command_parser = subparsers.add_parser(command)
        command_parser.add_argument("--runner-root", type=Path, required=True)
        if command != "verify-identities":
            command_parser.add_argument("--managed-root", type=Path, required=True)
        if command == "verify-snapshot":
            command_parser.add_argument("--snapshot", type=Path, required=True)
            command_parser.add_argument("--require-keepalive", action="store_true")
        else:
            command_parser.add_argument("--entries", type=Path, required=True)


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_add_pass_parsers', '_emit', '_judge_plist', '_judge_shown', '_judge_snapshot',
    '_run_verify_identities', '_run_verify_loaded', '_run_verify_snapshot', '_show', '_snapshot_identity',
)
