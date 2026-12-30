#!/usr/bin/env python3
"""The deploy evidence gate: prove ONE SHA deployable within ``phase0_budget_seconds``, then attest it.

Phase 0 of a deploy (for hstack itself: of ``release-tag.sh``). In order:

1. the exact-SHA quality verdict (``ensure_exact_quality``: reuse a green,
   wait on a live run, dispatch Main CI's quality-only mode when none exists;
   bounded by what is left of the budget). ``--no-dispatch`` refuses this
   producer too, while still reading and waiting on existing evidence;
2. the per-shard proofs (``deploy_evidence_shards``): every shard lane green
   within ``proof_ttl_hours`` on the SHA, or on an ancestor whose diff to the SHA touches nothing the suite
   covers (hstack#6236); the verdict names the head the proof ran on, and a missing proof names the SHA it
   needs (``needed_sha``). An ancestor's diff may also be covered by green exact-commit agent-pytest runs on
   the SHA, or on a commit with the same content for the file (``deploy_evidence_other_runs``), and a red one on the
   SHA refuses it (``deploy_evidence_agent_pytest``, programme row b8b), as does one
   whose result cannot be read, until a later full run on the SHA (``deploy_evidence_agent_lifetime``); a run on
   the SHA still running, or a journaled red gone from the listing, refuses it too
   (``deploy_evidence_agent_journal``). Skipped when ``shard_lanes`` is empty. A green shard verdict is kept and used
   again while nothing it rests on changed (``deploy_evidence_kept_verdict``), and walks take turns, a deploy first
   (``deploy_evidence_turn``; ``--background``: this pass gives way). The gate NEVER waits on shards: when
   some are owed it dispatches ``producer_workflow`` (unless a producer run that can bank them is already live,
   or ``--no-dispatch``) to bank proofs for the NEXT attempt, and refuses;
3. a sealed attestation (``deploy_evidence_attest``) with the check's start,
   end and duration, written whatever the verdict.

Exit codes: 0 SATISFIED; 1 MISSING (quality not green, or shards owed);
3 UNKNOWN (GitHub unreadable: never read as MISSING or SATISFIED); 2 usage.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy_evidence_agent_journal as journal  # noqa: E402
import deploy_evidence_agent_lifetime as lifetime  # noqa: E402
import deploy_evidence_agent_pytest as agent  # noqa: E402
import deploy_evidence_other_runs as other_runs  # noqa: E402
import deploy_evidence_shards as shards  # noqa: E402
import ensure_exact_quality as quality  # noqa: E402
from deploy_evidence_api import (  # noqa: E402
    EvidenceUnavailableError,
    as_list,
    as_mapping,
    configure_reads_from,
    field_text,
    gh_api,
    workflow_runs,
)
from deploy_evidence_attest import build, write  # noqa: E402
from deploy_evidence_config import CONFIG_PATH, EvidenceConfig, load  # noqa: E402
from deploy_evidence_deadline import DeadlineExpired, budget, remaining  # noqa: E402
from deploy_evidence_gh import gh  # noqa: E402
from deploy_evidence_kept_verdict import answered  # noqa: E402
from deploy_evidence_ratelimit import asked_again  # noqa: E402
from deploy_evidence_turn import in_turn  # noqa: E402
from deploy_evidence_unstarted import without_unstarted  # noqa: E402
from deploy_evidence_walk import note_judged  # noqa: E402
from deploy_evidence_window import window_block as _window_block  # noqa: E402
from ensure_exact_quality_decide import Decision, Exit  # noqa: E402

_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_UNKNOWN_QUALITY = frozenset({Exit.UNREADABLE})
_STATUS_PAGE = 100


def _quality(config: EvidenceConfig, sha: str, wait: float, *, dispatch: bool) -> Decision:
    dispatch_quality = quality.dispatch if dispatch else _refuse_quality_dispatch
    io = quality.Io(observe=quality.observe, contains=quality.contains, dispatch=dispatch_quality)
    return quality.ensure(config, sha, wait_seconds=max(wait, 1.0), io=io)


def _refuse_quality_dispatch(_config: EvidenceConfig, _sha: str) -> str:
    """Keep quality fail-closed while honoring ``--no-dispatch`` across all producers."""
    return "not dispatched (--no-dispatch)"


def _live_runs(config: EvidenceConfig, workflow: str) -> list[dict[str, object]]:
    """The runs not completed yet, each once, whatever they wait for: one held by its concurrency group is live too."""
    found = {run.get("id"): run for _status, asked in journal.live_queries(f"branch={config.branch}")
             for run in workflow_runs(config.repo, workflow, asked, login=config.github_login)}
    return without_unstarted(config, found.values(), datetime.now(UTC))


def _producer_live(config: EvidenceConfig) -> str:
    """The workflow of a live run that will bank the proofs, or ``""``.

    Any live producer run does. A live ``shard_callers`` run does only when the
    shard reader would accept it (``live_caller_banks``): a quality-only run
    or one testing another SHA produces no proof and suppresses nothing.
    """
    if _live_runs(config, config.producer_workflow):
        return config.producer_workflow
    for workflow, job in config.shard_callers:
        if any(shards.live_caller_banks(config, workflow, job, run) for run in _live_runs(config, workflow)):
            return workflow
    return ""


def branch_tip(config: EvidenceConfig) -> str:
    path = f"repos/{config.repo}/branches/{config.branch}"
    commit = as_mapping(as_mapping(gh_api(path, login=config.github_login), path).get("commit"), path)
    return str(field_text(commit, "sha", path))


def _full_run_live(config: EvidenceConfig, sha: str) -> str:
    """Why no dispatch is needed when only a FULL run on ``sha`` can answer (hstack#6890), or ``""``.

    A targeted run never defines the shard set, and a run that tests another commit proves nothing here, so neither
    suppresses the dispatch. One exception keeps repeated gate calls from piling up runs: a dispatch tests the branch
    tip, so a full run already live there is not repeated, and the message says it does not prove ``sha``.
    """
    producer = config.producer_workflow
    full = [run for run in _live_runs(config, producer) if run.get("event") in shards.COMPLETE_EVENTS
            and shards.TARGETED_RUN_MARK not in str(run.get("display_title"))]
    heads = {str(run.get("head_sha")) for run in full if shards.live_producer_tests_head(config, run)}
    if sha in heads or any(shards.live_dispatch_banks(run, producer, config, sha) for run in full):
        return f"a full {producer} run on {sha} is already live; it will bank the proofs"
    for workflow, job in config.shard_callers:
        if any(run.get("head_sha") == sha and shards.live_caller_banks(config, workflow, job, run)
               for run in _live_runs(config, workflow)):
            return f"a {workflow} run on {sha} is already live; it will bank the proofs"
    if heads and (tip := branch_tip(config)) in heads:
        return (f"not dispatched: a full {producer} run on the {config.branch} tip {tip} is already live and a "
                f"dispatch would repeat it; it does NOT prove {sha}")
    return ""


def bank_owed(config: EvidenceConfig, proof: shards.ShardProof, *, dispatch: bool,
              shards_input: tuple[int, ...] = (), full_sha: str = "") -> str:
    """Dispatch the producer for the owed shards WITHOUT waiting; says what it did.

    ``shards_input`` (shard numbers) makes it a targeted run of just those shards; empty is the whole matrix.
    ``full_sha``: only a full run on this commit answers, so no other live run suppresses the dispatch."""

    if not dispatch:
        return "not dispatched (--no-dispatch)"
    if full_sha:
        if waiting := _full_run_live(config, full_sha):
            return waiting
    elif live := _producer_live(config):
        return f"a {live} run is already live; it will bank the proofs"
    selection = ["-f", f"shards={','.join(str(number) for number in shards_input)}"] if shards_input else []
    proc = gh(["workflow", "run", config.producer_workflow, "--repo", config.repo, "--ref", config.branch, *selection],
              login=config.github_login)
    if proc.returncode != 0:
        return f"DISPATCH FAILED ({proc.returncode}): {proc.stderr.strip()}"
    return f"dispatched {config.producer_workflow} on {config.branch} (not waited on); re-run the gate once it is green"


def _full_run_needed(jobs: tuple[shards.ShardJob, ...], against: list[str]) -> bool:
    """Whether only a FULL run on the SHA answers: no complete run read may define the proof, or ``against`` (an
    unreadable or vanished agent-pytest run) is cleared by nothing else. Otherwise a targeted run can finish it."""
    return bool(against) or not any(job.complete and not job.covered_diff for job in jobs)


def _red_refusal(evidence: agent.AgentEvidence, ttl_hours: float) -> str:
    """What answers a red (rule 3): a newer green run WITH the whole-file credit; none if it names no exact files."""
    refusal = "not dispatched: an agent-pytest run on this SHA is red; a full run does not answer it"
    ages = f"it stops counting {ttl_hours:g} h (proof_ttl_hours) after its last update, or deploy a newer commit"
    if unnamed := [run.label for run in agent.unanswered_runs(evidence) if not run.named]:
        return f"{refusal}, nor does any green rerun: {', '.join(unnamed)} resolves to no exact test files; {ages}"
    if not evidence.runs or max(evidence.runs, key=lambda run: run.run_id).credits:
        return f"{refusal}, a newer green run of its files does"
    return (f"{refusal}, nor does a green rerun while agent_pytest.whole_file_credit is off (the rendered "
            f"AGENT_PYTEST_WHOLE_FILE_CREDIT is \"false\"): {ages}; declaring the credit (only if pytest_command "
            "keeps a whole test file's selection) lets a newer green run of its files answer it")


def _banking(config: EvidenceConfig, proof: shards.ShardProof, dispatch: bool, evidence: agent.AgentEvidence,
             reds: list[str], full_sha: str, *, live_only: bool) -> str:
    if reds:
        return _red_refusal(evidence, config.proof_ttl_hours)
    if live_only:  # the shards are proven: only the live run's completion answers it, never a producer run
        return "not dispatched: the shards are proven and only a live agent-pytest run on this SHA refuses it; its " \
               "completion answers it, a producer run does not: re-run the gate once it completes"
    try:
        return bank_owed(config, proof, dispatch=dispatch, full_sha=full_sha)
    except EvidenceUnavailableError as exc:
        return f"UNREADABLE producer runs, nothing dispatched: {exc}"


def _judged(proof: shards.ShardProof, reds: list[str], credit: agent.Credit | None) -> shards.ShardProof:
    """``proof`` refused by any unanswered red agent-pytest run on the SHA, or saying what agent-pytest credited."""
    if reds:
        return replace(proof, verdict=shards.Verdict.MISSING, message=f"{proof.message}; REFUSED: {'; '.join(reds)}")
    if credit is not None and credit.granted and proof.verdict is shards.Verdict.SATISFIED:
        return replace(proof, message=f"{proof.message}; agent-pytest covered the ancestor's diff: "
                                      f"{'; '.join(credit.granted)}")
    return proof


def _against(evidence: agent.AgentEvidence) -> list[lifetime.Unreadable]:
    """Every unanswered red and every unreadable run on the SHA, dated by its last update, for the journal."""
    stamps = dict(evidence.listed)
    reds = [lifetime.Unreadable(run.run_id, stamps[run.run_id], f"red, pytest status {run.rc}")
            for run in agent.unanswered_runs(evidence) if run.run_id in stamps]
    return [*reds, *evidence.unreadable]


def _read_agent(config: EvidenceConfig, sha: str, now: datetime) -> agent.AgentEvidence:
    """The agent-pytest evidence; a read failing partway journals what it saw first, then raises (UNKNOWN)."""
    try:
        return agent.read_evidence(config, sha, now)
    except journal.PartialRead as exc:
        assert isinstance(exc.evidence, agent.AgentEvidence)
        journal.remember(config, sha, _against(exc.evidence))
        raise


def _proof(config: EvidenceConfig, jobs: tuple[shards.ShardJob, ...], now: datetime, credit: agent.Credit | None,
           *others: object) -> shards.ShardProof:
    """The shard rule over ``jobs``, noted for the kept verdict with ``others``, the evidence that is no shard job."""
    proof = shards.judge(jobs, now, config.proof_ttl_hours)
    other_runs.refuse_unread(credit, proven=proof.verdict is shards.Verdict.SATISFIED)
    note_judged(jobs, *others, credit is not None and credit.granted)
    return proof


def _shard_block(config: EvidenceConfig, sha: str, now: datetime, dispatch: bool) -> tuple[str, dict[str, object]]:
    if not config.shard_lanes:
        return "SATISFIED", {"verdict": "SATISFIED", "message": "no shard lane configured"}
    try:
        evidence = _read_agent(config, sha, now)
        credit = other_runs.credit_for(config, evidence, sha)
        # The switch turns the journal off too: a disabled source never refuses.
        recorded = journal.remember(config, sha, _against(evidence)) if agent.enabled() else []
        # hstack#6307 item 3: with anything a full run must clear, walk the whole window, never stop at the first
        # satisfied verdict (an older full run on the SHA can be the one that clears it).
        stop_at = None if journal.needs_full_walk(evidence.unreadable, recorded, evidence.listed,
                                                  journal.window_start(config, now)) else now
        jobs = shards.read_producer_jobs(config, sha, now, satisfied_at=stop_at, credit=credit)
        proof = _proof(config, jobs, now, credit, evidence.listed, recorded)
    except (EvidenceUnavailableError, OSError) as exc:
        return "UNKNOWN", {"verdict": "UNKNOWN", "message": f"UNREADABLE: {exc}", "needed_sha": sha}
    reds = agent.unanswered_reds(evidence, sha)
    # hstack#6306: an unreadable run may be red; only a later full run on the SHA clears it, so it never stops banking.
    blind = lifetime.unreadable_reds(evidence.unreadable, sha, jobs)
    # hstack#6321/#6307: a run still running is not judged yet; a journaled red gone from the listing still blocks.
    gone = journal.vanished(recorded, (run_id for run_id, _ in evidence.listed), sha, jobs,
                            journal.window_start(config, now))
    against = reds + blind + list(evidence.live) + gone
    # A live run alone refuses a proven SHA, but no producer run answers it (the shard verdict is kept to tell).
    live_only = proof.verdict is shards.Verdict.SATISFIED and not reds + blind + gone
    proof = _judged(proof, against, credit)
    block: dict[str, object] = {"verdict": proof.verdict.name, "message": proof.message,
                                "proven": proof.proven, "owed": list(proof.owed),
                                "agent_pytest": agent.record(evidence, credit, against)}
    if proof.verdict is not shards.Verdict.SATISFIED:
        # hstack#6236: the proof must be a full run on THIS commit (or an ancestor with no covered diff).
        block["needed_sha"] = sha
        full_sha = sha if _full_run_needed(jobs, blind + gone) else ""
        block["banking"] = _banking(config, proof, dispatch, evidence, reds, full_sha, live_only=live_only)
    return proof.verdict.name, block


def judge_by_hand(wanted: tuple[str, ...], statuses: list[object]) -> tuple[str, dict[str, object]]:
    """PURE: each wanted context's NEWEST status on the commit must be success; GitHub lists newest first."""

    newest: dict[str, str] = {}
    for row in statuses:
        status = as_mapping(row, "commit status")
        newest.setdefault(str(status.get("context")), str(status.get("state")))
    owed = [context for context in wanted if newest.get(context) != "success"]
    if not owed:
        return "SATISFIED", {"verdict": "SATISFIED", "message": f"proven on this commit: {list(wanted)}"}
    seen = {context: newest.get(context, "absent") for context in owed}
    return "MISSING", {"verdict": "MISSING", "owed": owed,
                       "message": f"no success status on this exact commit for {seen}; run the by-hand check that "
                                  "posts it (deploy_evidence.by_hand_statuses)"}


def _read_statuses(config: EvidenceConfig, sha: str) -> list[object]:
    """Newest first, page by page, until every wanted context has its newest row or the listing ends."""

    rows: list[object] = []
    page = 1
    while True:
        path = f"repos/{config.repo}/commits/{sha}/statuses?per_page={_STATUS_PAGE}&page={page}"
        listing = as_list(gh_api(path, login=config.github_login), f"statuses of {sha}, page {page}")
        rows.extend(listing)
        seen = {str(as_mapping(row, "commit status").get("context")) for row in rows}
        if len(listing) < _STATUS_PAGE or seen.issuperset(config.by_hand_statuses):
            return rows
        page += 1


def _by_hand_block(config: EvidenceConfig, sha: str) -> tuple[str, dict[str, object]]:
    if not config.by_hand_statuses:
        return "SATISFIED", {"verdict": "SATISFIED", "message": "no by-hand status configured"}
    try:
        return judge_by_hand(config.by_hand_statuses, _read_statuses(config, sha))
    except EvidenceUnavailableError as exc:
        return "UNKNOWN", {"verdict": "UNKNOWN", "message": f"UNREADABLE: {exc}"}


def overall(quality_exit: Exit, shard_verdict: str, *, window_unreadable: bool = False,
            by_hand_verdict: str = "SATISFIED") -> str:
    """PURE: UNKNOWN beats MISSING beats SATISFIED; quality must be OK; an unreadable window is UNKNOWN."""

    if quality_exit in _UNKNOWN_QUALITY or "UNKNOWN" in (shard_verdict, by_hand_verdict) or window_unreadable:
        return "UNKNOWN"
    if quality_exit is not Exit.OK or shard_verdict != "SATISFIED" or by_hand_verdict != "SATISFIED":
        return "MISSING"
    return "SATISFIED"


def _unread_parts(config: EvidenceConfig) -> dict[str, object]:
    """What the record says of each phase until it is read, so a deadline never reads as evidence."""

    return {
        "repo": config.repo,
        "quality": {"verdict": "TIMEOUT", "message": "quality evidence was not completed before the deadline"},
        "shards": {"verdict": "UNKNOWN", "message": "shard evidence was not read before the deadline"},
        "by_hand": {"verdict": "UNKNOWN", "message": "by-hand statuses were not read before the deadline"},
        "window": {"active": None, "unreadable": True, "reason": "window was not read before the deadline"},
    }


def _collect(config: EvidenceConfig, sha: str, dispatch: bool) -> tuple[str, dict[str, object]]:
    parts = _unread_parts(config)
    stage = "quality"
    try:
        with budget(float(config.phase0_budget_seconds)):
            decision = _quality(config, sha, remaining() or float(config.phase0_budget_seconds), dispatch=dispatch)
            parts["quality"] = {"verdict": decision.exit.name, "message": decision.message,
                                "run_url": decision.run.run_url if decision.run else None,
                                "job_url": decision.run.job_url if decision.run else None}
            remaining()
            stage = "shards"
            shard_verdict, parts["shards"] = answered(
                config, sha, lambda: _shard_block(config, sha, datetime.now(UTC), dispatch))
            remaining()
            stage = "by_hand"
            by_hand_verdict, parts["by_hand"] = _by_hand_block(config, sha)
            remaining()
            stage = "window"
            window = _window_block(config, datetime.now(UTC))
            parts["window"] = window
            remaining()
            return overall(decision.exit, shard_verdict, window_unreadable=window["unreadable"] is True,
                           by_hand_verdict=by_hand_verdict), parts
    except DeadlineExpired as exc:
        parts["deadline"] = f"{exc} (expired in the {stage} phase)"
        print(f"deploy-evidence-gate: TIMEOUT: {parts['deadline']}; no workflow was cancelled", file=sys.stderr)
        return "UNKNOWN", parts


def _over_budget(cause: object, elapsed: float, budget_seconds: float) -> str:
    """PURE: the overrun is APPENDED to the expiry cause already recorded; it never replaces it."""

    overrun = (f"whole check took {elapsed:.1f}s against the {budget_seconds:g}s Phase 0 budget; "
               "evidence cannot pass")
    return f"{cause}; {overrun}" if cause else overrun


def run_gate(config: EvidenceConfig, sha: str, *, dispatch: bool) -> tuple[str, Path]:
    started = datetime.now(UTC)
    verdict, parts = _collect(config, sha, dispatch)
    finished = datetime.now(UTC)
    elapsed = (finished - started).total_seconds()
    if elapsed > config.phase0_budget_seconds:
        verdict = "UNKNOWN"
        parts["deadline"] = _over_budget(parts.get("deadline"), elapsed, config.phase0_budget_seconds)
    record = build(sha, verdict, parts, started, finished, config.phase0_budget_seconds)
    return verdict, write(config, record, finished)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prove one SHA deployable (exact-SHA quality + per-shard "
                                     "proofs) within the Phase 0 budget, and attest it. Never waits on shards.")
    parser.add_argument("--sha", required=True, help="the full 40-character lowercase commit SHA")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--no-dispatch", action="store_true", help="never dispatch quality or shard producers")
    parser.add_argument("--background", action="store_true",
                        help="give way to a deploy's check on this machine (deploy_evidence_turn)")
    parser.add_argument("--wait-for-quota", type=float, default=0.0, metavar="SECONDS",
                        help="ask again once the host's GitHub allowance has refilled, waiting this long at most")
    args = parser.parse_args(argv)
    if not _FULL_SHA.match(str(args.sha)):
        parser.error(f"--sha must be a full 40-character lowercase hex SHA, got {args.sha!r}")
    config = load(args.config)
    configure_reads_from(config)
    verdict, path = asked_again(
        lambda: in_turn(config, args.background, lambda: run_gate(config, str(args.sha), dispatch=not args.no_dispatch)),
        args.wait_for_quota)
    print(path.read_text(encoding="utf-8"), end="")
    print(f"deploy-evidence-gate: {verdict} for {args.sha}; attestation {path}", file=sys.stderr)
    return {"SATISFIED": 0, "MISSING": 1, "UNKNOWN": 3}[verdict]


if __name__ == "__main__":
    raise SystemExit(main())
