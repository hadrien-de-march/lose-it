#!/usr/bin/env python3
"""Refuse a workflow dispatch that omits an input the BASE config declares required (a consumer's retro F57).

On 2026-11-20 a builder re-proved 2 owed pytest shards with a bare ``gh workflow run deploy-candidate.yml``:
deploy-candidate reads an empty ``shards`` input as its FULL run, so 336 jobs were queued for 2 shards. The first
fix only changed printed instructions, and the bare dispatch recurred. So the gh wrapper calls this helper on every
``gh workflow run`` and every ``gh api .../actions/workflows/<wf>/dispatches``:

* exit 0: allowed (the workflow is not listed, every required input is given non-empty, the knob is absent, the
  base config cannot be read, which it says, or an override reason is set and logged);
* exit 1: refused, naming the workflow, the missing inputs, the config key and the hint the config gives; or naming
  the git read of the base that gave no answer in time.

The map is read from the BASE branch (``origin/<default>:.hstack.yaml``), so a branch cannot drop it::

    gh_wrapper:
      workflow_required_inputs:
        deploy-candidate.yml: [shards]          # short form
        other.yml:                              # long form, with the hint printed on a refusal
          inputs: [target]
          hint: "python3 scripts/x.py --dry-run lists the targets"

A workflow is named in the command by its file name, its numeric id or its name; the id and the name are read from
GitHub through the real gh, as gh resolves them, and one that cannot be read is refused. Inputs this check cannot
see are refused for a listed workflow: stdin (``gh workflow run --json``, ``gh api --input -``), an ``--input`` that
is not a regular file, and a typed ``-F <name>=@<file>`` field (gh reads the file after this check). The override
log records the workflow, the missing inputs and the reason, never the argv or gh's error text (stderr only). A
deliberate run without them sets ``<PREFIX>_WORKFLOW_DISPATCH_OVERRIDE='<reason>'``, appended to
``workflow-dispatch-overrides.jsonl`` under ``$HSTACK_AGENT_AUDIT_DIR`` (default ``~/.hstack/agent-audit``). A
scheduled (cron) run never goes through gh, so it needs no override.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

from gh_theme_tracker_guard import GitTimeout, UnreadableBase, base_config_text, base_ref, child_block, strip_comment

CONFIG_KEY = "gh_wrapper.workflow_required_inputs"
AUDIT_DIR_ENV = "HSTACK_AGENT_AUDIT_DIR"
OVERRIDE_LOG = "workflow-dispatch-overrides.jsonl"
_VALUE_FLAGS = frozenset({
    "-R", "--repo", "--hostname", "-f", "--raw-field", "-F", "--field", "-r", "--ref", "-X", "--method",
    "-H", "--header", "-q", "--jq", "-t", "--template", "--input", "--cache", "-p", "--preview",
})
_FIELD_FLAGS = frozenset({"-f", "--raw-field", "-F", "--field"})
_DISPATCH_ENDPOINT = re.compile(
    r"(?:^|/)repos/([^/]+/[^/]+)/actions/workflows/([^/?#]+)/dispatches/?(?:[?#].*)?$", re.IGNORECASE
)
_API_INPUT = re.compile(r"^inputs\[([^\]]+)\]$")
_API_URL_HOST = re.compile(r"^https?://([^/]+)/", re.IGNORECASE)
#: GitHub's own API hosts, whose gh host drops ``api.``; an enterprise server's name is kept whole.
_GITHUB_API_HOST = re.compile(r"^api\.(github\.com|[^.]+\.ghe\.com)$", re.IGNORECASE)


class GuardError(Exception):
    """The dispatch cannot be judged safely; the message names the cause."""


@dataclass
class Requirement:
    inputs: tuple[str, ...]
    hint: str = ""


@dataclass
class Dispatch:
    """One workflow dispatch: what gh is asked to run, where (``[HOST/]OWNER/REPO``) and the inputs it carries."""

    spelling: str
    workflow: str | None
    repo: str | None
    inputs: dict[str, str] = field(default_factory=dict)
    opaque: str = ""
    private: bool = False  # ``opaque`` quotes the command or gh, so it is told on stderr and never logged
    body_path: str | None = None


def _flow_list(text: str, where: str) -> tuple[str, ...]:
    """``[a, 'b']`` as a tuple of names; anything else raises :class:`GuardError`."""
    body = text.strip()
    if not (body.startswith("[") and body.endswith("]")):
        raise GuardError(f"{where} is {text!r}; write the inputs as a flow list such as [shards]")
    items = tuple(item.strip().strip("'\"") for item in body[1:-1].split(",") if item.strip())
    if not items or any(not item for item in items):
        raise GuardError(f"{where} is {text!r}; it names no input")
    return items


def _entry(name: str, inline: str, block: list[str]) -> Requirement:
    where = f"{CONFIG_KEY}.{name}"
    if inline:
        return Requirement(_flow_list(inline, where))
    values: dict[str, str] = {}
    indent = min((len(row) - len(row.lstrip()) for row in block), default=0)
    for row in block:
        if len(row) - len(row.lstrip()) == indent:
            key, _, value = row.strip().partition(":")
            values[key.strip().strip("'\"")] = value.strip()
    if "inputs" not in values:
        raise GuardError(f"{where} has no 'inputs:' list")
    return Requirement(_flow_list(values["inputs"], f"{where}.inputs"), values.get("hint", "").strip("'\""))


def _depth(row: str) -> int:
    return len(row) - len(row.lstrip())


def _refuse_sequence(row: str) -> None:
    if row.split()[:1] == ["-"]:
        raise GuardError(f"{CONFIG_KEY} requires a mapping of workflow files, found sequence entry {row.strip()!r}")


def _mapping_block(lines: Sequence[str], key: str) -> list[str]:
    """:func:`child_block` of ``key``; a sequence is refused, also at the key's own indent, where it reads as empty."""
    present = [line for line in lines if line.strip()]
    top = min(map(_depth, present), default=0)
    for row, after in zip(present, present[1:]):
        if _depth(row) == top and row.strip().partition(":")[0].strip("'\"") == key:
            _refuse_sequence(after)
    return child_block(lines, key)


def required_inputs(config_text: str) -> dict[str, Requirement]:
    """``gh_wrapper.workflow_required_inputs`` of ``config_text`` by workflow file; absent means none."""
    lines = [strip_comment(line) for line in config_text.splitlines()]
    try:
        rows = _mapping_block(_mapping_block(lines, "gh_wrapper"), "workflow_required_inputs")
    except UnreadableBase as exc:
        raise GuardError(f"{CONFIG_KEY}: {exc}") from exc
    indent = min(map(_depth, rows), default=0)
    entries: list[tuple[str, str, list[str]]] = []
    for row in rows:
        if _depth(row) == indent:
            _refuse_sequence(row)
            name, _, inline = row.strip().partition(":")
            entries.append((name.strip().strip("'\""), inline.strip(), []))
        else:
            entries[-1][2].append(row)
    return {name: _entry(name, inline, block) for name, inline, block in entries}


def _split_flag(token: str) -> tuple[str, str | None]:
    """``(flag, inline value or None)`` for ``--name=value``, ``-xVALUE``/``-x=VALUE`` or a bare flag."""
    if token.startswith("--"):
        name, eq, value = token.partition("=")
        return name, value if eq else None
    if len(token) > 2 and token[:2] in _VALUE_FLAGS:
        return token[:2], token[2:].removeprefix("=")
    return token, None


def _scan(argv: Sequence[str]) -> tuple[list[str], list[tuple[str, str]], bool]:
    """Positionals, ``(flag, value)`` pairs of the value flags, and whether ``--json`` (stdin inputs) is set."""
    positionals: list[str] = []
    flags: list[tuple[str, str]] = []
    stdin_json = False
    index = 0
    while index < len(argv):
        token = argv[index]
        index += 1
        if token == "--":
            positionals.extend(argv[index:])
            break
        if not token.startswith("-") or token == "-":
            positionals.append(token)
            continue
        name, value = _split_flag(token)
        if name == "--json":  # ``--json[=true|false]``: the last one wins, as in gh
            stdin_json = value is None or value.strip().lower() not in ("false", "f", "0")
            continue
        if name in _VALUE_FLAGS:
            if value is None:
                value = argv[index] if index < len(argv) else ""
                index += 1
            flags.append((name, value))
    return positionals, flags, stdin_json


def _fields(flags: Sequence[tuple[str, str]], *, api: bool = False) -> dict[str, str]:
    """``key -> value`` of the field flags, the last one winning as in gh.

    A typed field (``-F``/``--field``) whose value starts with ``@`` is read by gh from a file (``@-``: stdin) AFTER
    this check, so its value is unknown here: it counts as empty, never as proof of a non-blank input. So does a
    typed ``null`` of ``gh api`` (*api*), which gh sends as a JSON null; ``gh workflow run`` sends it as text."""
    fields: dict[str, str] = {}
    for name, argument in flags:
        key, eq, value = argument.partition("=")
        if name in _FIELD_FLAGS and eq:
            unseen = value.startswith("@") or (api and value == "null")
            fields[key] = "" if name in ("-F", "--field") and unseen else value
    return fields


def _api_body_inputs(path: str) -> dict[str, str]:
    """The ``inputs`` of a ``gh api --input <file>`` JSON body; raises :class:`GuardError` when unreadable.

    Only a REGULAR file is read: a pipe, a device or a missing path would be consumed or cannot be read twice.
    ``null``, a list or an object is no value: it is left out, so it never satisfies a required input."""
    if not Path(path).is_file():
        raise GuardError(f"the --input body {path!r} is not a regular file, so its inputs cannot be checked")
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GuardError(f"cannot read the --input body {path!r}: {exc}") from exc
    inputs = body.get("inputs", {}) if isinstance(body, dict) else None
    if not isinstance(inputs, dict):
        raise GuardError(f"the --input body {path!r} has no 'inputs' object")
    return {str(key): str(value) for key, value in inputs.items() if isinstance(value, (str, int, float))}


def _last(flags: Sequence[tuple[str, str]], *names: str) -> str | None:
    return next((value for name, value in reversed(flags) if name in names), None)


def parse_dispatch(argv: Sequence[str]) -> Dispatch | None:
    """The dispatch ``argv`` asks gh for, or ``None`` when it is not one."""
    positionals, flags, stdin_json = _scan(argv)
    if positionals[:2] == ["workflow", "run"]:
        given = _last(flags, "-R", "--repo") or os.environ.get("GH_REPO") or ""
        repo = "/".join(re.sub(r"^https?://", "", given).split("/")[-3:]) or None  # [HOST/]OWNER/REPO, as gh takes it
        workflow = positionals[2] if len(positionals) > 2 else None
        opaque = "gh workflow run --json reads the inputs from stdin" if stdin_json else ""
        return Dispatch("gh workflow run", workflow, repo, _fields(flags), opaque)
    match = _DISPATCH_ENDPOINT.search(positionals[1]) if positionals[:1] == ["api"] and len(positionals) > 1 else None
    if match is None:
        return None
    url = _API_URL_HOST.match(positionals[1])  # an absolute URL names its host, else --hostname does
    host = _GITHUB_API_HOST.sub(r"\1", url.group(1)) if url else _last(flags, "--hostname")
    repo = f"{host}/{match.group(1)}" if host else match.group(1)
    dispatch = Dispatch("gh api .../dispatches", unquote(match.group(2)), repo)
    body = _last(flags, "--input")
    if body == "-":
        dispatch.opaque = "gh api --input - reads the body from stdin"
    elif body is not None:
        dispatch.body_path = body  # read only once the workflow is known to be listed
    else:
        dispatch.inputs = {m.group(1): v for k, v in _fields(flags, api=True).items() if (m := _API_INPUT.match(k))}
    return dispatch


def _workflow_metadata(real_gh: str, repo: str | None, workflow: str, jq: str) -> str:
    """``jq`` of ``workflow`` (file name or id) in ``[HOST/]OWNER/REPO``, by the real gh; else :class:`GuardError`."""
    parts = (repo or "{owner}/{repo}").split("/")
    route = f"repos/{'/'.join(parts[-2:])}/actions/workflows/{workflow}"
    host = ["--hostname", parts[0]] if len(parts) > 2 else []
    try:
        done = subprocess.run([real_gh, "api", route, "--jq", jq, *host], capture_output=True, text=True,
                              timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GuardError(f"cannot read {jq} of workflow {workflow} ({route}): {exc}") from exc
    if done.returncode != 0 or not done.stdout.strip():
        detail = (done.stderr.strip().splitlines() or ["empty answer"])[-1]
        raise GuardError(f"cannot read {jq} of workflow {workflow} ({route}): {detail}")
    return done.stdout.rstrip("\n")


def guarded_workflow(dispatch: Dispatch, guarded: Sequence[str], real_gh: str) -> str | None:
    """The listed workflow file ``dispatch`` runs, or ``None`` when it runs none of them.

    gh resolves a numeric id, a file name, or else the workflow's NAME as GitHub records it; the id and the
    name are read from GitHub the same way, never from the YAML (whose quoting and comments gh does not see)."""
    if dispatch.workflow is None:
        raise GuardError(f"{dispatch.spelling} names no workflow; name it so its required inputs can be checked")
    wanted = dispatch.workflow.rsplit("/", 1)[-1].casefold()
    if wanted.isdigit():
        path = _workflow_metadata(real_gh, dispatch.repo, dispatch.workflow, ".path")
        wanted = path.strip().rsplit("/", 1)[-1].casefold()
    for filename in guarded:
        if filename.casefold() == wanted:
            return filename
    if wanted.endswith((".yml", ".yaml")) or dispatch.spelling.startswith("gh api"):
        return None
    for filename in guarded:
        if _workflow_metadata(real_gh, dispatch.repo, filename, ".name").casefold() == dispatch.workflow.casefold():
            return filename
    return None


def missing_inputs(dispatch: Dispatch, requirement: Requirement) -> list[str]:
    return [name for name in requirement.inputs if not dispatch.inputs.get(name, "").strip()]


def log_override(reason: str, dispatch: Dispatch, workflow: str, missing: Sequence[str]) -> Path:
    """Append the override to the audit log and return its path; an unwritable log raises :class:`OSError`.

    The record names the workflow, the missing inputs and the reason, and why it was not checked unless that is
    ``private``: a header or field value (a token, for one), a file name or gh's error text never reaches the disk."""
    log_dir = Path(os.environ.get(AUDIT_DIR_ENV) or Path.home() / ".hstack" / "agent-audit")
    log_dir.mkdir(parents=True, exist_ok=True)
    record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),  # noqa: UP017 - any python3 (3.9)
              "cwd": os.getcwd(), "workflow": workflow, "spelling": dispatch.spelling, "missing": list(missing),
              "reason": reason, "opaque": "(told on stderr only)" if dispatch.private else dispatch.opaque}
    path = log_dir / OVERRIDE_LOG
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    return path


def refusal(dispatch: Dispatch, workflow: str, what: str, ref: str, hint: str, override_var: str) -> str:
    lines = [
        f"hstack/gh: BLOCKED - {dispatch.spelling} {dispatch.workflow} {what},",
        f"hstack/gh: and {ref}:.hstack.yaml {CONFIG_KEY} requires them for {workflow} (retro F57).",
        "hstack/gh: A dispatch without them runs the workflow's DEFAULT (often its full, most expensive run).",
    ]
    if hint:
        lines.append(f"hstack/gh: use: {hint}")
    lines.append(f"hstack/gh: A deliberate run without them: export {override_var}='<reason>' "
                 f"(logged to ${AUDIT_DIR_ENV}/{OVERRIDE_LOG}).")
    return "\n".join(lines)


def _judge(dispatch: Dispatch, real_gh: str) -> tuple[str, str, Requirement, list[str]] | None:
    """``(ref, workflow, requirement, missing)`` for a dispatch to refuse, ``None`` to allow it."""
    try:
        ref = base_ref()
        text = base_config_text(ref)
    except GitTimeout as exc:
        raise GuardError(str(exc)) from exc
    except UnreadableBase as exc:
        print(f"hstack/gh: WARNING - cannot read {CONFIG_KEY} at the base ({exc}); allowing the dispatch "
              "unchecked (workflow dispatch guard, retro F57).", file=sys.stderr)
        return None
    requirements = required_inputs(text)
    workflow = guarded_workflow(dispatch, sorted(requirements), real_gh) if requirements else None
    if workflow is None:
        return None
    if dispatch.body_path is not None:
        try:
            dispatch.inputs = _api_body_inputs(dispatch.body_path)
        except GuardError as exc:  # the workflow is known: an override still records it and the inputs it lacks
            dispatch.opaque, dispatch.private = str(exc), True
    missing = missing_inputs(dispatch, requirements[workflow])
    return (ref, workflow, requirements[workflow], missing) if missing or dispatch.opaque else None


def _overridden(override_var: str, dispatch: Dispatch, workflow: str, missing: Sequence[str]) -> bool:
    """True when ``override_var`` carries a reason and the override was logged; an unwritable log refuses. The line it
    prints says why the dispatch could not be checked, when it could not (a git that timed out, a body nobody reads)."""
    reason = os.environ.get(override_var, "").strip()
    if not reason:
        return False
    try:
        path = log_override(reason, dispatch, workflow, missing)
    except OSError as exc:
        print(f"hstack/gh: BLOCKED - {override_var} is set but the override cannot be logged: {exc}",
              file=sys.stderr)
        return False
    unchecked = f" (not checked: {dispatch.opaque})" if dispatch.opaque else ""
    print(f"hstack/gh: OVERRIDE - {override_var}={reason!r}: dispatching {workflow} without "
          f"{', '.join(missing) or 'checked inputs'}{unchecked}; logged to {path}.", file=sys.stderr)
    return True


def _refuse_unjudgeable(exc: GuardError, override_var: str) -> int:
    """A dispatch the guard cannot judge: refused unless an override is set (logged; a git time-out with its text)."""
    told = str(exc), not isinstance(exc.__cause__, GitTimeout)
    if _overridden(override_var, Dispatch("an unjudged dispatch", None, None, {}, *told), "<unjudged>", []):
        return 0
    print(f"hstack/gh: BLOCKED - {exc} (workflow dispatch guard, retro F57).", file=sys.stderr)
    print(f"hstack/gh: A deliberate dispatch anyway: export {override_var}='<reason>' "
          f"(logged to ${AUDIT_DIR_ENV}/{OVERRIDE_LOG}).", file=sys.stderr)
    return 1


def main(argv: Sequence[str]) -> int:
    """``gh_workflow_dispatch_guard.py <override-var> <real-gh> -- <gh argv>``: 0 allows, 1 refuses."""
    if len(argv) < 3 or argv[2] != "--":
        print("hstack/gh: BLOCKED - usage: gh_workflow_dispatch_guard.py <override-var> <real-gh> -- <gh argv>",
              file=sys.stderr)
        return 1
    override_var, real_gh, gh_argv = argv[0], argv[1], list(argv[3:])
    try:
        dispatch = parse_dispatch(gh_argv)
        verdict = _judge(dispatch, real_gh) if dispatch is not None else None
    except GuardError as exc:
        return _refuse_unjudgeable(exc, override_var)
    if verdict is None or dispatch is None:
        return 0
    ref, workflow, requirement, missing = verdict
    if _overridden(override_var, dispatch, workflow, missing):
        return 0
    what = (f"cannot be checked: {dispatch.opaque}" if dispatch.opaque
            else f"omits required input(s) {', '.join(missing)} (each must be given non-empty)")
    print(refusal(dispatch, workflow, what, ref, requirement.hint, override_var), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
