"""Split out of ``main_ci_supersede`` to keep both under the size cap (#1489); ``main_ci_supersede``
re-exports these names.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_dispatch_supersede import (
    Ancestry,
    ancestry_pairs,
    fans_out,
    verified_sha,
)
from main_ci_supersede_decide import (  # sibling split of main_ci_supersede (#1489)
    _DEFAULT_MAX_CANCELS,
    _DEFAULT_PROTECT_AGE_MIN,
    _SHA_RE,
    _log,
    _parse_iso_epoch,
    _require_str,
)
from main_ci_supersede_model import CancelAction, MainCiRun
from main_ci_verdict_clock import DEFAULT_OVERDUE_MIN

# Re-exported so callers and tests reach the breaker through this module.
from main_ci_verdict_starvation import (
    DEFAULT_VERDICT_STARVATION_RUNS,
)


def _require_sha(mapping: dict[str, object], key: str) -> str:
    value = _require_str(mapping, key)
    if _SHA_RE.fullmatch(value) is None:
        raise ValueError(f"run field {key!r} must be a lowercase 40-hex commit SHA, got {value!r}")
    return value


def _head_branch(run_obj: dict[str, object], run_id: int) -> str | None:
    """The run's ``head_branch``, or None for a row that cannot be on any branch.

    GitHub's REST workflow-run schema declares ``head_branch`` as
    ``string | null``. A null-branch run is by construction NOT on the default
    branch, so it can never enter the K chain or be a cancel candidate — but
    raising on it aborted the WHOLE decision for a direct/raw caller and left
    every genuinely superseded main run running. Skip it, loudly. An ABSENT key
    or an empty string is still a malformed payload and fails loud.
    """
    if "head_branch" in run_obj and run_obj["head_branch"] is None:
        _log(f"run {run_id}: head_branch is null -- not a default-branch run, skipped")
        return None
    head_branch = _require_str(run_obj, "head_branch")
    if not head_branch:
        raise ValueError("run field 'head_branch' must be a non-empty string")
    return head_branch


def _parse_ancestry(run_obj: dict[str, object]) -> Ancestry | None:
    """The optional ``ancestry`` enrichment ``main_ci_supersede_runs.sh`` writes.

    Shape: ``{"of": <sha>, "strict": true|false}`` for an answered compare, or
    ``{"of": <sha>, "error": <text>}`` for a failed one (strict unknown). A
    malformed object raises: a schema drift must not read as a proof.
    """
    raw = run_obj.get("ancestry")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"run field 'ancestry' must be an object, got {raw!r}")
    of_sha = raw.get("of")
    if not isinstance(of_sha, str) or _SHA_RE.fullmatch(of_sha) is None:
        raise ValueError(f"ancestry field 'of' must be a lowercase 40-hex SHA, got {of_sha!r}")
    if "error" in raw:
        error = raw["error"]
        if not isinstance(error, str):
            raise ValueError(f"ancestry field 'error' must be a string, got {error!r}")
        return Ancestry(of_sha, None, error)
    strict = raw.get("strict")
    if type(strict) is not bool:
        raise ValueError(f"ancestry field 'strict' must be a boolean, got {strict!r}")
    return Ancestry(of_sha, strict)


def _display_title(run_obj: dict[str, object]) -> str | None:
    title = run_obj.get("display_title")
    if title is not None and not isinstance(title, str):
        raise ValueError(f"run field 'display_title' must be a string or null, got {title!r}")
    return title


def _parse_runs(payload: object) -> list[MainCiRun]:
    """Narrow the ``gh api`` JSON payload into typed ``MainCiRun`` rows.

    Accepts either the raw ``{"workflow_runs": [...]}`` envelope or a bare list
    of run objects, so callers may pre-filter with ``--jq`` or pass the whole
    response.
    """
    if isinstance(payload, dict):
        if "workflow_runs" not in payload:
            raise ValueError("run envelope is missing required 'workflow_runs' key")
        raw_runs: object = payload["workflow_runs"]
    else:
        raw_runs = payload
    if not isinstance(raw_runs, list):
        raise ValueError("expected a list of runs (or a {workflow_runs: [...]} envelope)")
    runs: list[MainCiRun] = []
    for item in raw_runs:
        run = _parse_run(item)
        if run is not None:
            runs.append(run)
    return runs


def _parse_run(item: object) -> MainCiRun | None:
    """One run object as a ``MainCiRun``; ``None`` for a run with no head branch. Validates in field order."""
    if not isinstance(item, dict):
        raise ValueError(f"each run must be a JSON object, got {item!r}")
    run_obj: dict[str, object] = item
    run_id_raw = run_obj.get("id")
    if not isinstance(run_id_raw, int):
        raise ValueError(f"run field 'id' must be an integer, got {run_id_raw!r}")
    head_branch = _head_branch(run_obj, run_id_raw)
    if head_branch is None:
        return None
    run_attempt_raw = _run_attempt(run_obj)
    conclusion_raw = _conclusion(run_obj)
    status = _require_str(run_obj, "status")
    created_epoch = _parse_iso_epoch(_require_str(run_obj, "created_at"), fallback=0)
    updated_epoch = _updated_epoch(run_obj, created_epoch, run_attempt_raw)
    run_started_epoch = _parse_iso_epoch(run_obj.get("run_started_at"), fallback=created_epoch)
    did_start = _did_start(run_obj, status, conclusion_raw, run_started_epoch, created_epoch)
    head_sha = _require_sha(run_obj, "head_sha")
    event = _require_str(run_obj, "event")
    return MainCiRun(
        run_id=run_id_raw, run_attempt=run_attempt_raw, head_sha=head_sha, head_branch=head_branch,
        event=event, status=status, conclusion=conclusion_raw,
        created_epoch=created_epoch, updated_epoch=updated_epoch, run_started_epoch=run_started_epoch,
        did_start=did_start,
        verified_sha=verified_sha(event, head_sha, _display_title(run_obj)),
        ancestry=_parse_ancestry(run_obj), fans_out=fans_out(event, _display_title(run_obj)),
    )


def _run_attempt(run_obj: dict[str, object]) -> int:
    run_attempt_raw = run_obj.get("run_attempt", 1)
    if type(run_attempt_raw) is not int or run_attempt_raw < 1:
        raise ValueError(f"run field 'run_attempt' must be a positive integer, got {run_attempt_raw!r}")
    return run_attempt_raw


def _conclusion(run_obj: dict[str, object]) -> str | None:
    conclusion_raw = run_obj.get("conclusion")
    if conclusion_raw is not None and not isinstance(conclusion_raw, str):
        raise ValueError(f"run 'conclusion' must be a string or null, got {conclusion_raw!r}")
    return conclusion_raw


def _updated_epoch(run_obj: dict[str, object], created_epoch: int, run_attempt: int) -> int:
    if "updated_at" in run_obj:
        return _parse_iso_epoch(_require_str(run_obj, "updated_at"), fallback=0)
    if run_attempt > 1:
        # Reruns retain their original created_at. Without updated_at there
        # is no sound way to place the latest attempt relative to a newer
        # row's completion, so fail closed instead of reverting to the
        # starvation-prone creation chronology.
        raise ValueError("rerun field 'updated_at' is required when run_attempt is greater than 1")
    # Backward-compatible direct/pre-filtered payloads for first
    # attempts have no rerun chronology ambiguity.
    return created_epoch


def _did_start(
    run_obj: dict[str, object], status: str, conclusion: str | None, run_started_epoch: int, created_epoch: int
) -> bool:
    # did_start = "this run occupied a runner" (only such runs count toward
    # the K chain — a queued run GitHub auto-cancels never pinned the stamp).
    # GROUND TRUTH is whether any JOB ran, which needs the per-run jobs API,
    # so the callers (ci-janitor-sweeps.sh + the push workflow, via the shared
    # scripts/main_ci_supersede_runs.sh) pre-compute it and pass an explicit
    # ``did_start`` field — authoritative when present.
    #
    # The timestamp fallback below is used ONLY when a caller does not enrich
    # (direct CLI, tests). ``run_started_at > created_at`` proves a run left
    # the queue. Equal/null timestamps on a completed cancellation are
    # ambiguous: either a queued auto-cancel or an instant start within the
    # same second. Direct mode must conservatively COUNT that row; defaulting
    # it to False lets K instant-start preemptions disappear and defeats the
    # starvation bound. Production callers still probe these rows and pass
    # explicit jobs-API ground truth, preserving the queued-auto-cancel
    # optimization without weakening the fail-closed fallback.
    if "did_start" in run_obj:
        did_start_raw = run_obj["did_start"]
        if type(did_start_raw) is not bool:
            raise ValueError(f"run field 'did_start' must be a boolean when present, got {did_start_raw!r}")
        return did_start_raw
    return run_started_epoch > created_epoch or (
        status == "completed" and conclusion == "cancelled" and run_started_epoch <= created_epoch
    )


def run_needs_jobs_probe(run: MainCiRun) -> bool:
    """True when only the per-run jobs API can decide this run's ``did_start``.

    A run whose ``run_started_at`` is not strictly after ``created_at`` is
    AMBIGUOUS: GitHub stamps ``run_started_at == created_at`` at creation (and
    leaves it null on a freshly-created row, which parses to the same epoch) and
    only advances it once a runner picks the run up. So an equal/null-timestamp row
    is EITHER a queued/gate-held row that never ran OR a zero-queue instant start
    that ran within the same second. Timestamps cannot separate them — the caller
    resolves it by probing the run's jobs (any job with a non-null ``started_at`` ⇒
    it ran). A run that provably ran (``run_started_epoch > created_epoch``) is
    never ambiguous.

    ``did_start`` gates a cancellation decision — hence needs the authoritative
    probe — for two ambiguous row kinds:

    * a completed ``cancelled`` run — its ``did_start`` is counted toward (or
      skipped by) the starvation K-chain; and
    * a live ``waiting``/``requested`` row — these deployment/approval-gate states
      can be reached EITHER before the first job (never ran) OR after earlier jobs
      already occupied a runner (an ``in_progress`` run whose next job hit the
      gate). ``decide`` free-reaps a pre-start row ONLY when ``not did_start``, so a
      same-second instant start that then gate-held must be PROVEN started or it is
      wrongly free-reaped past the K/K+2 bound, and a live row never otherwise
      carries a jobs-API-enriched flag.

    Rows that need NO probe: ``queued``/``pending`` are pre-runner by definition (a
    run cannot return to them after starting), so ``did_start`` is unambiguously
    False; ``in_progress`` is always K-bounded regardless of ``did_start``; a
    completed non-cancelled row produced a verdict; and any row that provably ran
    (``run_started_epoch > created_epoch``) is unambiguous.
    """
    if run.run_started_epoch > run.created_epoch:
        return False  # provably ran — unambiguous, no probe needed
    if run.status == "completed":
        return run.conclusion == "cancelled"
    return run.status in ("waiting", "requested")


def _print_ambiguous_ids(
    runs: Sequence[MainCiRun],
    main_branch: str,
) -> int:
    """``--ambiguous-ids`` mode: print run ids that need a jobs probe, one per line.

    The shared fetch helper (scripts/main_ci_supersede_runs.sh) pipes the raw run
    list here to learn EXACTLY which rows to spend a per-run jobs API call on — a
    bounded set: equal/null-timestamp cancelled runs back to the last completion,
    plus the live PRE-START rows whose free-reap-vs-K-bound decision now needs a
    ground-truth ``did_start``. Live main-branch pre-start runs are few,
    so the enrichment stays small.
    """
    for run in runs:
        if run.head_branch == main_branch and run_needs_jobs_probe(run):
            sys.stdout.write(f"{run.run_id}\n")
    return 0


def _print_ancestry_pairs(runs: Sequence[MainCiRun], main_branch: str) -> int:
    """``--ancestry-pairs`` mode: print ``<run_id>\\t<base_sha>\\t<head_sha>`` per proof needed.

    main_ci_supersede_runs.sh asks the compare API about each pair and stamps
    the answer back as the run's ``ancestry`` field before the decision runs.
    """
    for run_id, base_sha, head_sha in ancestry_pairs(runs, main_branch):
        sys.stdout.write(f"{run_id}\t{base_sha}\t{head_sha}\n")
    return 0


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:  # loud: a mistyped knob must not silently no-op
        raise SystemExit(f"main_ci_supersede: {name}={raw!r} is not an integer: {exc}")
    if value < 0:
        raise SystemExit(f"main_ci_supersede: {name}={raw!r} must be a non-negative integer")
    return value


@dataclasses.dataclass
class _Cli:
    main_sha: str = ""
    main_branch: str = ""
    now_epoch: int | None = None
    ambiguous_ids_mode: bool = False
    ancestry_pairs_mode: bool = False
    include_status: bool = False


def _parse_cli(argv: Sequence[str]) -> _Cli:
    cli = _Cli()
    args = list(argv)
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--main-sha":
            i += 1
            cli.main_sha = args[i] if i < len(args) else ""
        elif arg == "--main-branch":
            i += 1
            cli.main_branch = args[i] if i < len(args) else ""
        elif arg == "--now":
            i += 1
            cli.now_epoch = _now_arg(args, i)
        elif arg == "--ambiguous-ids":
            cli.ambiguous_ids_mode = True
        elif arg == "--ancestry-pairs":
            cli.ancestry_pairs_mode = True
        elif arg == "--include-status":
            cli.include_status = True
        else:
            raise SystemExit(f"main_ci_supersede: unknown argument {arg!r}")
        i += 1
    return cli


def _now_arg(args: Sequence[str], i: int) -> int:
    if i >= len(args):
        raise SystemExit("main_ci_supersede: --now requires an epoch value")
    try:
        return int(args[i])
    except ValueError:
        raise SystemExit(f"main_ci_supersede: --now requires an integer epoch, got {args[i]!r}") from None


def _payload_from_stdin() -> object:
    raw = sys.stdin.read()
    if not raw.strip():
        raise SystemExit("main_ci_supersede: no run-list JSON on stdin")
    try:
        payload: object = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"main_ci_supersede: stdin is not valid JSON: {exc}")
    return payload


def _resolve_main_branch(runs: Sequence[MainCiRun], main_branch: str) -> str:
    if main_branch:
        return main_branch
    branches = {run.head_branch for run in runs}
    if len(branches) > 1:
        rendered = ", ".join(sorted(branches))
        raise SystemExit(
            f"main_ci_supersede: --main-branch is required for a mixed-branch run list (found: {rendered})"
        )
    return next(iter(branches), "")


def _require_main_sha(main_sha: str) -> None:
    if not main_sha:
        raise SystemExit("main_ci_supersede: --main-sha <current main head> is required")
    if _SHA_RE.fullmatch(main_sha) is None:
        raise SystemExit(f"main_ci_supersede: --main-sha must be a lowercase 40-hex commit SHA, got {main_sha!r}")


def _decision_knobs() -> tuple[int, int, int, int]:
    """``(K, protect age in seconds, verdict-starvation threshold, overdue bound in seconds)`` from the environment."""
    max_cancels = _env_int("MAIN_CI_SUPERSEDE_MAX_CANCELS", _DEFAULT_MAX_CANCELS)
    protect_age_sec = _env_int("MAIN_CI_SUPERSEDE_PROTECT_AGE_MIN", _DEFAULT_PROTECT_AGE_MIN) * 60
    verdict_starvation_runs = _env_int("MAIN_CI_VERDICT_STARVATION_RUNS", DEFAULT_VERDICT_STARVATION_RUNS)
    if verdict_starvation_runs < 1:
        raise SystemExit(
            f"main_ci_supersede: MAIN_CI_VERDICT_STARVATION_RUNS={verdict_starvation_runs} must be at least 1 "
            "(0 would declare every tick a drought and disable supersede-cancel entirely)"
        )
    overdue_sec = _env_int("MAIN_CI_VERDICT_OVERDUE_MIN", DEFAULT_OVERDUE_MIN) * 60
    return max_cancels, protect_age_sec, verdict_starvation_runs, overdue_sec


def _write_actions(actions: Sequence[CancelAction], include_status: bool) -> None:
    for action in actions:
        # Preserve the original two-column contract for the push-triggered
        # caller. The janitor opts into the decision-time status + attempt +
        # did_start preconditions that it revalidates at its final mutation
        # boundary. did_start is emitted as true, false (the shell readback
        # compares it against that literal) or cancelled (start_state). A dispatch
        # candidate appends its superseder's run id as a LAST column, so a push
        # row keeps the exact five-column shape.
        if include_status:
            superseder_col = "" if action.superseded_by is None else f"\t{action.superseded_by}"
            sys.stdout.write(
                f"{action.run_id}\t{action.expected_status}\t{action.expected_attempt}\t"
                f"{action.start_state}\t{action.reason}{superseder_col}\n"
            )
        else:
            sys.stdout.write(f"{action.run_id}\t{action.reason}\n")
