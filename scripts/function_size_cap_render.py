"""Are the managed files a change brings the exact render of a setting it changed, at the same ``hstack_version``?

A sync that changes the pin is verified by the drift guard. A consumer can also change a SETTING of ``.hstack.yaml``,
keep the pin and sync: files appear that hstack wrote. The change wrote their ledger entries itself, so these prove
nothing (hstack#7873).

One proof counts, and it is the drift guard's own: ``check_managed_drift.sh`` renders the PINNED TAG from a trusted
source, with the head's settings as data, and compares every managed file, its mode and both ledgers with the head.
It runs here from the BASE's copy and without the pull request's text, so no ``Mitigates`` line passes for a proof.
When one file differs, nothing the change brings is trusted. Without an answer nothing is trusted either, and stderr
names the cause.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from functools import cache
from pathlib import Path

from function_size_cap_config import CONFIG_PATH
from function_size_cap_git import WORKING_TREE, _git, paths_in_revision, read_batch, read_revision

GUARD = "scripts/check_managed_drift.sh"
#: The guard also exits 0 when it had nothing to render, so its exit status alone is no proof.
VERIFIED = "check_managed_drift: verified same-version adoption re-render. Pass."
#: In every cause that a later attempt may not meet; ``size_check_answer.py`` keeps no refusal that says it.
NOT_MADE = "the trusted render could not be made"
#: Under the 300 s that ``size_merge_gate.py`` gives the whole check.
LIMIT_SECONDS = 200.0
STOP_SECONDS = 15.0
#: Of a long answer, this many lines from its start and from its end: a trace names its error last.
CAUSE_LINES = 6
PROGRESS = re.compile(r"check_managed_drift: (starting|finished|waiting for|resolved merge-base|PR-head ledger audit)")
#: What another caller of the guard may have set: other files, another proof, another repository.
NOT_PASSED_ON = frozenset((
    "PR_BODY_FILE", "MANIFEST_PATH", "HSTACK_YAML", "SYNC_EXCLUDES_ARTIFACT_PATH", "SYNC_EXCLUDE_YAML_PATH",
    "BLOCKS_LEDGER_PATH", "HSTACK_PIN_PARSER", "HSTACK_TRUSTED_WHEEL", "HSTACK_TRUSTED_WHEEL_SHA256",
    "HSTACK_TRUSTED_SOURCE_COMMIT", "BASH_ENV", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_SHALLOW_FILE",
))


class _NotTrusted(Exception):
    """The files the change brings stay gated; the message is the cause."""


def _config_text(repo: Path, revision: str) -> str | None:
    if revision == WORKING_TREE:
        there = (repo / CONFIG_PATH).is_file()
    else:
        there = CONFIG_PATH in paths_in_revision(repo, revision)
    return read_revision(repo, revision, CONFIG_PATH) if there else None


def _repeated_key(text: str) -> str | None:
    """A key that one mapping of ``text`` holds twice: readers differ on which one counts."""
    import yaml

    seen: set[int] = set()
    waiting: list[object] = [yaml.compose(text, Loader=yaml.SafeLoader)]
    while waiting:
        node = waiting.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            waiting += node.value
        elif isinstance(node, yaml.MappingNode):
            keys = [str(key.value) for key, _value in node.value if isinstance(key, yaml.ScalarNode)]
            if twice := next((key for key in keys if keys.count(key) > 1), None):
                return twice
            waiting += [part for pair in node.value for part in pair]
    return None


def _setting_changed(repo: Path, base: str, head: str) -> bool:
    """Whether the head keeps the base's ``hstack_version`` and changes something else in ``.hstack.yaml``."""
    import yaml

    before, after = _config_text(repo, base), _config_text(repo, head)
    if before is None or after is None or before == after:
        return False
    try:
        old, new = yaml.safe_load(before), yaml.safe_load(after)
        if not isinstance(old, dict) or not isinstance(new, dict) or old == new:
            return False
        if old.get("hstack_version") != new.get("hstack_version"):
            return False
        twice = _repeated_key(after)
    except yaml.YAMLError as error:
        raise _NotTrusted(f"{CONFIG_PATH} does not parse: {error}") from error
    if twice is not None:
        raise _NotTrusted(f"{CONFIG_PATH} holds the key {twice!r} twice, so it has no one meaning to render")
    return True


def _guard_bytes(repo: Path, base: str) -> bytes:
    if _git(repo, "ls-tree", base, "--", GUARD).split()[:2] not in (["100644", "blob"], ["100755", "blob"]):
        raise _NotTrusted(f"{NOT_MADE}: the base holds no {GUARD}")
    name = f"{base}:{GUARD}"
    return read_batch(repo, [name])[name]


def _environment(base: str, head: str) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if name not in NOT_PASSED_ON}
    if not env.get("HSTACK_TRUSTED_SOURCE") and env.get("HSTACK_REPO"):
        env["HSTACK_TRUSTED_SOURCE"] = env["HSTACK_REPO"]
    return {**env, "GITHUB_BASE_SHA": base, "GITHUB_HEAD_SHA": head}


def _stop(child: subprocess.Popen[bytes]) -> None:
    """End the guard; on SIGTERM it stops its own steps and removes its files."""
    for sign in (signal.SIGTERM, signal.SIGKILL):
        if child.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, sign)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=STOP_SECONDS)


def _without_login(line: str) -> str:
    return re.sub(r"(://)[^/@\s]+@", r"\1***@", line)


def _run_guard(repo: Path, guard: Path, env: dict[str, str]) -> tuple[int, list[str]]:
    """The guard's exit status and the lines it printed."""
    log = guard.with_suffix(".log")
    with log.open("wb") as out:
        try:
            child = subprocess.Popen(["bash", str(guard)], cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                     stderr=out, start_new_session=True)
        except OSError as error:
            raise _NotTrusted(f"{NOT_MADE}: bash did not start: {error}") from error
        try:
            code = child.wait(timeout=LIMIT_SECONDS)
        except subprocess.TimeoutExpired as late:
            said = log.read_text(encoding="utf-8", errors="replace").splitlines()
            raise _NotTrusted(f"{NOT_MADE}: {GUARD} did not finish in {LIMIT_SECONDS:.0f} s; its last line: "
                              f"{_without_login(said[-1]) if said else '<none>'}") from late
        finally:
            _stop(child)
    return code, log.read_text(encoding="utf-8", errors="replace").splitlines()


def _cause(said: list[str]) -> str:
    told = [_without_login(line) for line in said if line and not PROGRESS.match(line)]
    if len(told) > 2 * CAUSE_LINES:
        told = [*told[:CAUSE_LINES], "...", *told[-CAUSE_LINES:]]
    return "\n".join(f"  {line}" for line in told) or "  <it printed nothing>"


def _verify(repo: Path, base: str, head: str) -> None:
    """Return only when the guard rendered the pinned tag and the whole head equals that render."""
    if head == WORKING_TREE:
        raise _NotTrusted("the render is compared with a commit; commit the sync first")
    old, new = (_git(repo, "rev-parse", "--verify", f"{revision}^{{commit}}").strip() for revision in (base, head))
    with tempfile.TemporaryDirectory(prefix="hstack-setting-render-") as folder:
        guard = Path(folder) / Path(GUARD).name
        guard.write_bytes(_guard_bytes(repo, old))
        code, said = _run_guard(repo, guard, _environment(old, new))
    if code == 0 and VERIFIED in said:
        return
    what = "the head is not the exact render of its settings" if code == 1 else NOT_MADE
    raise _NotTrusted(f"{what} ({GUARD} exit {code}):\n{_cause(said)}")


@cache
def rendered_by_a_setting(repo: Path, base: str, head: str) -> bool:
    """Whether every managed file at ``head`` is the render of a setting changed at an unchanged pin.

    ``False`` and silent when no setting changed. Asked once per range in one process: a render takes seconds.
    """
    started = time.monotonic()
    try:
        if not _setting_changed(repo, base, head):
            return False
        _verify(repo, base, head)
    except _NotTrusted as cause:
        print(f"::warning::a setting of {CONFIG_PATH} changed at the same hstack_version, but the managed files this "
              f"change brings stay gated: {cause}", file=sys.stderr)
        return False
    print(f"managed files: the head is the exact render of its changed settings at the same hstack_version, verified "
          f"in {time.monotonic() - started:.1f} s", file=sys.stderr)
    return True
