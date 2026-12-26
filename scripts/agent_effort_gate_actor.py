"""The agent gate's actor-budget check (programme actor-budgets-2026-12, row 4; docs/plans/actor-budgets-2026-12.md).

A NEW subagent launch above the ``mechanical`` ceiling (haiku, low effort) is refused while the launching repo's
runtime actor is OVER its budget of AI (% of its own weekly limit per hour), RAM or CPUs, as
``actor_budgets.py check`` (beside this file) answers it from the newest measure of the host's history. The budgets
are config (``actor_budgets:``, OPERATOR RULING 2026-12-01, DECIDED on QuantTradingPoule#18222, comments 7316500222
and 7318102239: each actor's measured peak x 1.5; CPU budgets are caps).

* A launch at or under the mechanical ceiling is never refused for budget: shedding to Haiku/low is the way through.
* A ``Budget override: <reason>`` line passes, logged like the gate's other budget overrides.
* A resume (SendMessage) is never checked here: running work is never stopped.
* UNKNOWN never refuses: a stale history, a check that is not installed, fails or times out each ALLOW, with a
  warning. A host with no history (nothing is measured here) allows silently: the check resolves the history the
  way ``history record`` writes it (``$HSTACK_ACTOR_HISTORY_LOG``, else ``actor_budgets.history.path``) and answers
  OK under ``--if-history`` when the file does not exist; this gate never guesses that path (hstack#5666).
* A check that is not installed beside the gate (a consumer of the ``agent_safety`` group alone) cannot resolve that
  history, so its absence warns only where the host shows budgets: a history at ``$HSTACK_ACTOR_HISTORY_LOG`` or the
  default path, or an ``actor_budgets:`` block in the repo's ``.hstack.yaml`` (a configured history path lives
  there). Elsewhere nothing is measured and the launch allows silently, as before #5718.

The repo is the ``repo.slug`` of the ``.hstack.yaml`` above this file's directory (the repository whose settings
registered the hook), else the hook's ``cwd``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

# The gate imports this module after putting its own directory on ``sys.path``, so its helpers import back from it.
from agent_effort_gate import BUDGET_KEY, BUDGET_LOG_NAME, append_override, ceiling_breaches, tagged_value

PREFIX = "hstack/agent-effort-gate"
CHECKER = "actor_budgets.py"
CHECKED = ("ai_percent_per_hour", "ram_gib", "cpus")
EXIT_OVER = 75
HISTORY_ENV = "HSTACK_ACTOR_HISTORY_LOG"
DEFAULT_HISTORY = Path(".hstack") / "actor-resources" / "history.jsonl"
#: The check reads one history file and the config, never measuring (--no-measure); far longer means it is stuck.
TIMEOUT_SECONDS = 20.0
_SLUG = re.compile(r"""^\s+slug:\s*["']?([^"'\s#]+)""")


def repo_slug(root: Path) -> str:
    """``repo.slug`` of ``root/.hstack.yaml``, "" when it has none (read by line: this hook imports no YAML)."""
    try:
        lines = (root / ".hstack.yaml").read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    in_repo = False
    for line in lines:
        if line.rstrip() == "repo:":
            in_repo = True
        elif in_repo and line[:1] not in ("", " ", "\t", "#"):
            return ""
        elif in_repo and (match := _SLUG.match(line)):
            return match.group(1)
    return ""


def budgets_evident(root: Path, env: Mapping[str, str], home: Path) -> bool:
    """Whether a missing checker is worth a warning: the host keeps a history or ``root`` declares budgets.

    Read only when ``actor_budgets.py`` is absent, so it decides a warning, never whether a check runs (hstack#5666).
    """
    if Path(env.get(HISTORY_ENV) or home / DEFAULT_HISTORY).is_file():
        return True
    try:
        lines = (root / ".hstack.yaml").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    return any(line.rstrip() == "actor_budgets:" for line in lines)


def hook_cwd(raw: str) -> str:
    """The ``cwd`` of the hook input, else this process's working directory."""
    try:
        payload: object = json.loads(raw)
    except ValueError:
        payload = None
    cwd = payload.get("cwd") if isinstance(payload, dict) else None
    return cwd if isinstance(cwd, str) and cwd else os.getcwd()


def run_check(checker: Path, repo: str, cwd: str, runtime: str = "claude") -> tuple[dict[str, object] | None, str]:
    """Return the usable verdict and any Codex diagnostic, or the reason the verdict is unavailable."""
    # -E, not -I: the checker imports its siblings from its own directory, which -I would leave off sys.path.
    command = [sys.executable, "-E", str(checker), "check", "--runtime", runtime, "--no-measure", "--if-history",
               "--json",
               "--cwd", cwd, *(["--repo", repo] if repo else [])]
    command += [part for name in CHECKED for part in ("--resource", name)]
    # Existing Codex registrations have a five-second outer deadline; return the shared UNKNOWN warning first.
    timeout = 2 if runtime == "codex" else TIMEOUT_SECONDS
    try:
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, f"{checker} could not run ({type(error).__name__}: {error})"
    try:
        answer: object = json.loads(done.stdout)
    except ValueError:
        answer = None
    if done.returncode not in (0, EXIT_OVER) or not isinstance(answer, dict):
        return None, f"{checker} exited {done.returncode}: {(done.stderr or done.stdout).strip()[:300]}"
    diagnostic = done.stderr.strip() if runtime == "codex" else ""
    return {str(key): value for key, value in answer.items()}, diagnostic


def over_text(answer: Mapping[str, object]) -> str:
    cells = answer.get("resources")
    named = [f"{cell.get('resource')} {cell.get('used')} > {cell.get('budget')}" for cell in
             (cells if isinstance(cells, list) else []) if isinstance(cell, dict) and cell.get("state") == "OVER"]
    measure = answer.get("measure")
    taken = measure.get("taken_at") if isinstance(measure, dict) else None
    return f"actor {answer.get('actor')} is OVER its budget: {'; '.join(named)} (measure of {taken})"


def _refusal(answer: Mapping[str, object], asked: str, runtime: str) -> str:
    model = "haiku" if runtime == "claude" else "a Codex mechanical model"
    return (f"{PREFIX}: Agent launch refused, {over_text(answer)}. While an actor is over budget it launches no "
            f"subagent above the mechanical ceiling ({model}, low effort): {asked}. "
            f"Shed: launch at low effort on {model}, queue the work, or wait for the next measure;"
            " running agents are never stopped. `Budget override: <reason>` "
            "passes, logged. Budgets: `actor_budgets.py budgets` (config with its ruling, DECIDED on "
            "QuantTradingPoule#18222).")


def _override(answer: Mapping[str, object], reason: str, session: object, log: Path) -> tuple[str | None, str]:
    entry: dict[str, object] = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "session": session,
                                "check": "actor-budget", "actor": answer.get("actor"), "over": answer.get("over"),
                                "reason": reason}
    try:
        append_override(log, entry)
    except OSError as error:
        return f"{PREFIX}: Agent launch refused, {over_text(answer)}, and its budget override could not be logged " \
               f"to {log}: {error}", ""
    return None, f"{PREFIX}: budget override ({over_text(answer)}); reason: {reason}; logged to {log}."


def _unknown(answer: Mapping[str, object] | None, problem: str) -> str:
    problems = answer.get("problems") if answer is not None else None
    why = problem or ("; ".join(map(str, problems)) if isinstance(problems, list) and problems
                      else "a budgeted reading is missing, or a lower bound under its budget")
    return f"{PREFIX}: WARNING (launch allowed): the actor budget is UNKNOWN: {why}."


def _reading_warning(answer: Mapping[str, object], diagnostic: str, audit: Path, session: object) -> str:
    if not diagnostic:
        return ""
    actor = answer.get("actor")
    warning = f"{PREFIX}: actor budget warning for {actor}: {diagnostic}"
    log = audit / "actor-budget-warnings.jsonl"
    try:
        append_override(log, {"session": session, "actor": actor, "warning": diagnostic,
                              "measure": answer.get("measure"), "verdict": answer.get("verdict")})
    except OSError as error:
        message = f"{warning} (could not record the warning in {log}: {error})"
        print(message, file=sys.stderr)
        return message
    return warning


def verdict(raw: str, fields: dict[str, object], session: object, audit: Path, runtime: str = "claude",
            breaches_for: Callable[[str, str, str], list[str]] = ceiling_breaches) -> tuple[str | None, str]:
    """``(refusal or None, message)`` for one Agent launch; an override is logged in ``audit``'s budget log."""
    above_mechanical = breaches_for("mechanical", str(fields.get("model")), str(fields.get("effort")))
    if not above_mechanical:
        return None, ""
    here = Path(__file__).resolve().parent
    checker = here / CHECKER
    if not checker.is_file():
        if not budgets_evident(here.parent, os.environ, Path.home()):
            return None, ""
        return None, f"{PREFIX}: WARNING: the actor budget was not checked: {checker} is not installed beside the gate."
    answer, problem = run_check(checker, repo_slug(here.parent), hook_cwd(raw), runtime)
    if answer is None:
        return None, _unknown(answer, problem)
    note = _reading_warning(answer, problem, audit, session)
    if answer.get("verdict") == "UNKNOWN":
        return None, " ".join(filter(None, (_unknown(answer, ""), note)))
    if answer.get("verdict") != "OVER":
        return None, note
    reason = tagged_value(fields, BUDGET_KEY)
    if reason:
        refusal, override_note = _override(answer, reason, session, audit / BUDGET_LOG_NAME)
        return refusal, " ".join(filter(None, (override_note, note)))
    asked = f"model {fields.get('model')!r}, effort {fields.get('effort')!r}: {'; '.join(above_mechanical)}"
    return _refusal(answer, asked, runtime), note
