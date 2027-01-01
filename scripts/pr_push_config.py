#!/usr/bin/env python3
"""Where the push record lives, and who this session is — read, never guessed.

Split out of ``pr_push_record.py`` to keep that module under the fleet's
400-line file cap once it grew a config-resolution layer the QTP donor never
had (QTP hardcoded ``~/.loseit/pr-push-record.jsonl``; canonical reads
``pr_push.record_dir`` from the consuming repo's ``.hstack.yaml`` instead, so
one script serves every consumer without baking in a project name).

``configured_record_dir`` returning ``None`` is not a failure: it is the
``PRPushPolicy.record_dir`` default, meaning this consumer has not opted into
the mechanism, same shape as ``scratch.ramdisk_mb = 0``. ``session_id``
returning ``None`` is also not a failure: it means this PROCESS cannot name
itself, so every verdict it produces must be UNKNOWN rather than a guessed OWN.

``configured_record_dir`` parses ``.hstack.yaml`` through ``hstack.config``
(the SAME parser ``.hstack.yaml``'s own knob is validated against), never a
regex over the raw file: a hand-rolled line pattern accepted a comment after
a quoted value as part of the path, swallowed an unquoted value's trailing
comment INTO the path, and read any ``record_dir:`` key anywhere in the file,
not only inside ``pr_push:``. The real parser rejects
all three shapes the same way ``hstack sync`` would.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from hstack.pr_push_guards_policy import PrePushGuard
    from hstack.pr_push_policy import PRPushPolicy

#: ``CLAUDE_CODE_MESSAGING_SOCKET=/tmp/cc-socks/<pid>.sock`` — the main
#: session's PID, INHERITED by every subagent it spawns. That inheritance is
#: the whole point: a subagent's push must read as OWN to the session that
#: spawned it. Not consumer-specific: it names the Claude Code tool, not a
#: fleet repo.
SOCKET_ENV: Final = "CLAUDE_CODE_MESSAGING_SOCKET"
#: Explicit override for a manually assigned session identity, e.g. a runner
#: or a shell with no messaging socket. Deliberately NOT per-consumer-prefixed
#: (unlike ``pr_push.record_dir``): a record's key already carries the full
#: repo identity (host+path), so two repos sharing this value on one host
#: cannot collide — it would just mean the same session pushed to both.
SESSION_ENV: Final = "HSTACK_SESSION_ID"
#: Explicit override for the record directory (tests, and a runtime whose
#: identity differs from the checkout it runs in), read before ``.hstack.yaml``.
_RECORD_DIR_OVERRIDE: Final = "HSTACK_PR_PUSH_RECORD_DIR"
#: ``pr_push.record_failure: fail`` as a line of a config that could not be read as a whole.
_ASKS_TO_FAIL: Final = re.compile(r"^[ \t]+record_failure:[ \t]*[\"']?fail[\"']?[ \t]*(?:#.*)?$", re.MULTILINE)
#: The record's file name inside the configured directory.
RECORD_FILE_NAME: Final = "pr-push-record.jsonl"


class ConfigUnavailableError(RuntimeError):
    """``.hstack.yaml`` exists but ``pr_push.record_dir`` could not be read.

    Raised for BOTH failure classes a caller cannot safely tell apart at the
    point it needs an answer: ``hstack`` is not importable in THIS
    interpreter (a consumer whose installed ``hstack`` predates
    ``PRPushPolicy``, or whose ``pr-push.sh`` runs under a bare ``python3``
    outside the venv ``hstack`` actually lives in -- measured as a real gap
    in the "safe to recommend universally" promise),
    and a malformed ``.hstack.yaml`` ``load_config`` itself refuses. Named so
    a caller can choose to treat "cannot determine" the same as "not
    configured" — a push that reaches this point has ALREADY succeeded
    either way — rather than let a raw ``ModuleNotFoundError`` or
    ``HstackConfigError`` traceback through.
    """


def _bridge_hstack_package() -> None:
    """Prefer a source checkout's ``src/hstack`` over an installed package.

    Mirrors ``duty-expectation.py``'s bridge exactly, and for the same
    reason it is independent of ``configured_record_dir``'s ``start``
    parameter (test-injected fixtures point at a bare directory, never at
    this script's own checkout): a consumer has ``hstack`` pip-installed and
    no ``src/hstack``, so this never fires for them; inside a checkout that
    ships the package alongside this script, that tree is what this file was
    written against, and PREPENDING (not appending) means it wins over a
    stale installed copy.
    """
    own_root = repo_root()
    src = own_root / "src"
    if (src / "hstack").is_dir() and str(src) not in sys.path:
        sys.path.insert(0, str(src))


def repo_root(start: Path | None = None) -> Path:
    """The directory holding ``.hstack.yaml``, found by walking up.

    Mirrors ``duty-expectation.py``'s ``_repo_root``: this script ships at
    ``templates/scripts/`` and is symlinked into ``scripts/``, and
    ``resolve()`` follows the link, so a fixed parent hop would land in the
    wrong tree.
    """
    here = (start or Path(__file__)).resolve()
    for candidate in (here, *here.parents):
        if (candidate / ".hstack.yaml").is_file():
            return candidate
    return here.parent


def configured_record_dir(
    env: dict[str, str] | None = None, start: Path | None = None
) -> Path | None:
    """``pr_push.record_dir`` from ``.hstack.yaml``, expanded, or None.

    None when the override is unset AND ``.hstack.yaml`` does not exist
    (the ordinary state for a repo that has not run ``hstack init`` at
    all, or a caller pointed at a bare directory in a test).

    Raises :class:`ConfigUnavailableError` when ``.hstack.yaml`` DOES
    exist but the answer cannot be produced -- ``hstack`` is not importable
    in this interpreter, or the file is malformed, or is missing a required
    top-level key unrelated to ``pr_push``. Neither is swallowed into
    ``None``: a caller that read a "not configured" answer out of a genuine
    read failure would believe it opted out when it never got the chance to
    say so.
    """
    source = os.environ if env is None else env
    override = source.get(_RECORD_DIR_OVERRIDE, "").strip()
    if override:
        return Path(override).expanduser()
    config_path = repo_root(start) / ".hstack.yaml"
    if not config_path.is_file():
        return None
    record_dir = _load_pr_push_policy(config_path).record_dir
    return Path(record_dir).expanduser() if record_dir else None


def _load_pr_push_policy(config_path: Path) -> PRPushPolicy:
    """The ``pr_push`` block of ``config_path`` through ``hstack.config``, or raise."""
    _bridge_hstack_package()
    try:
        from hstack.config import load_config

        return load_config(config_path).pr_push
    except Exception as exc:
        raise ConfigUnavailableError(f"could not resolve pr_push from {config_path}: {exc}") from exc


def record_failure_fails(start: Path | None = None) -> bool:
    """Whether a push that landed without its record must end non-zero (``pr_push.record_failure: fail``).

    A config that cannot be read is one of the reasons why a push stays unrecorded, and the one that would hide this
    very setting: its text is then searched for the line, so a repository that asked for the failure gets it. Where
    even the text cannot be read, nobody knows what was asked: that is said, and the push ends as by default.
    """
    config_path = repo_root(start) / ".hstack.yaml"
    if not config_path.is_file():
        return False
    try:
        return str(getattr(_load_pr_push_policy(config_path), "record_failure", "warn")) == "fail"
    except ConfigUnavailableError:
        try:
            text = config_path.read_bytes().decode("utf-8", errors="replace")
        except OSError as exc:
            print(f"pr-push-record: WARNING — cannot read {config_path} ({exc}), so nobody knows whether "
                  "`pr_push.record_failure` is `fail`; read as `warn`", file=sys.stderr)
            return False
        return _ASKS_TO_FAIL.search(text) is not None


def configured_static_preflight(target_root: Path) -> tuple[str, ...] | None:
    """The checks ``target_root``'s ``.hstack.yaml`` lists under ``pr_push.static_preflight``, or None.

    None when the repository lists none (no file, or no such key): the caller
    runs its own default list. The policy then holds the default of the
    INSTALLED ``hstack``, which can be newer than this script and name a check
    it does not have, or older and lack one it has. A list in the file is
    returned as it stands. Raises :class:`ConfigUnavailableError` when the file
    exists but cannot be read, for the reason given there; the caller decides,
    loudly, what to do about it.
    """
    config_path = target_root / ".hstack.yaml"
    if not config_path.is_file():
        return None
    listed = _load_pr_push_policy(config_path).static_preflight
    return listed if _lists_static_preflight(config_path) else None


def _lists_static_preflight(config_path: Path) -> bool:
    """Whether the file itself has the key; ``load_config`` has accepted the file by now."""
    import yaml

    try:
        block = yaml.safe_load(config_path.read_text(encoding="utf-8")).get("pr_push")
        return block is not None and "static_preflight" in block
    except (OSError, UnicodeDecodeError, yaml.YAMLError, AttributeError, TypeError) as exc:
        raise ConfigUnavailableError(f"{config_path} changed while it was read: {exc}") from exc


class DeclaredCheck(Protocol):
    """The fields of ``hstack.pr_push_preflight_checks_policy.PreflightCheck`` the scripts read."""

    @property
    def name(self) -> str: ...
    @property
    def command(self) -> tuple[str, ...]: ...
    @property
    def remedy(self) -> str: ...
    @property
    def cwd(self) -> str: ...
    @property
    def needs(self) -> tuple[str, ...]: ...
    @property
    def reads(self) -> tuple[str, ...]: ...
    @property
    def python(self) -> str: ...
    @property
    def uses_base(self) -> bool: ...


def configured_preflight_checks(target_root: Path) -> tuple[tuple[DeclaredCheck, ...], str]:
    """``pr_push.preflight_checks`` of ``target_root``'s ``.hstack.yaml``, and the repository's env prefix.

    Raises :class:`ConfigUnavailableError` when the file exists but cannot be read: the preflight then refuses. An
    installed ``hstack`` that predates the key refuses a config that declares it, so a missing field means none.
    """
    config_path = target_root / ".hstack.yaml"
    if not config_path.is_file():
        return (), ""
    checks = getattr(_load_pr_push_policy(config_path), "preflight_checks", ())
    if not checks:
        return (), ""
    from hstack.config import load_config

    return checks, load_config(config_path).repo.env_var_prefix


def configured_reuse_green_hours(target_root: Path) -> int:
    """``agent_pytest.reuse_green_hours`` of ``target_root``'s ``.hstack.yaml``: how long a push may reuse a run.

    Raises :class:`ConfigUnavailableError` when it cannot be read, or when the installed ``hstack`` predates the
    key: the caller then reuses nothing.
    """
    config_path = target_root / ".hstack.yaml"
    _bridge_hstack_package()
    try:
        from hstack.config import load_config

        return int(load_config(config_path).agent_pytest.reuse_green_hours)
    except Exception as exc:
        raise ConfigUnavailableError(f"could not resolve agent_pytest.reuse_green_hours from {config_path}: "
                                     f"{exc}") from exc


def configured_prepush(target_root: Path) -> tuple[tuple[PrePushGuard, ...], str]:
    """``pr_push.prepush_guards`` and ``pr_push.prepush_skip_rulings`` of ``target_root``'s ``.hstack.yaml``.

    No guard and the default registry path when the repository has no ``.hstack.yaml``. Raises
    :class:`ConfigUnavailableError` when the file exists but cannot be read or holds a bad entry: the guard set
    then refuses, it never guesses a list.
    """
    config_path = target_root / ".hstack.yaml"
    if not config_path.is_file():
        return (), "scripts/prepush_skip_rulings.json"
    policy = _load_pr_push_policy(config_path)
    return policy.prepush_guards, policy.prepush_skip_rulings


class StaticRule(Protocol):
    """The fields of ``hstack.pr_push_static_rules_policy.StaticRule`` the scripts read (``hstack`` ships no types)."""

    @property
    def name(self) -> str: ...
    @property
    def command(self) -> tuple[str, ...]: ...
    @property
    def files(self) -> tuple[str, ...]: ...
    @property
    def reads(self) -> tuple[str, ...]: ...


def configured_static_rules(config_text: str) -> tuple[tuple[StaticRule, ...], int, str]:
    """``pr_push.prepush_static_rules``, ``prepush_static_timeout_seconds`` and ``prepush_skip_rulings``.

    ``config_text`` is the checked-out commit's ``.hstack.yaml``, which the caller has seen name the first
    key. Only the ``pr_push`` block is
    parsed (every push pays for this read, and the whole ``hstack.config`` takes six times as long to import). Raises
    :class:`ConfigUnavailableError` when the text cannot be parsed or holds a bad entry: the caller then refuses.
    """
    _bridge_hstack_package()
    try:
        import yaml

        from hstack.pr_push_policy import parse_pr_push

        policy = parse_pr_push(Path(".hstack.yaml"), yaml.safe_load(config_text))
    except Exception as exc:
        raise ConfigUnavailableError(f"could not resolve pr_push from the committed .hstack.yaml: {exc}") from exc
    return policy.prepush_static_rules, policy.prepush_static_timeout_seconds, policy.prepush_skip_rulings


def session_id(env: dict[str, str] | None = None) -> str | None:
    """This session's identity, or None when it cannot be established.

    None is NOT an error: it means every verdict from this process must be
    UNKNOWN, because a session that cannot name itself cannot recognise its
    own push either. Guessing an identity here would manufacture a false OWN,
    which is the one direction this whole mechanism exists to prevent.
    """
    source = os.environ if env is None else env
    explicit = source.get(SESSION_ENV, "").strip()
    if explicit:
        return f"env:{explicit}"
    socket_path = source.get(SOCKET_ENV, "").strip()
    if socket_path:
        stem = Path(socket_path).stem.strip()
        if stem:
            return f"claude:{stem}"
    return None
