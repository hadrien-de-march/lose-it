"""Read the deploy-evidence group's rendered policy from ``deploy_evidence_config.json``.

ONE rendered file (written by ``hstack sync`` from the ``deploy_evidence:``
block of ``.hstack.yaml``) carries every per-consumer value the group's scripts
read, so the verifier, the window, the exact-SHA quality helper and the gate
can never disagree about which job is the exact-SHA gate or how long a proof
lives. The reader is strict: a missing file, an unknown schema version, a
missing required key or a value of the wrong type RAISES naming the file and
the key. Only ``fast_platform`` (default true) and ``partition_fence`` (default
``assignment``) may be omitted.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent / "deploy_evidence_config.json"
SCHEMA_VERSION = 7
#: Optional keys (hstack#4324) need no schema bump: an older render omits them and gets these defaults, an older
#: reader ignores them.
DEFAULT_ETAG_CACHE_NAME = "gh-etag-cache"
#: The reference consumer waits at most 40 s, sized against its 120 s lookup watchdog. Phase 0's budget here is
#: 600 s and GitHub's guidance for the secondary limit is a minute, so a 60 s ``Retry-After`` is waited out.
DEFAULT_RATE_LIMIT_MAX_WAIT_SECONDS = 120
#: Optional, hstack#4341: the first-parent commits ``newest_green_quality_sha`` walks from the tip.
DEFAULT_NEWEST_GREEN_SCAN_LIMIT = 20
#: Optional: how long a green shard verdict is kept for its commit (0 = never), and the part of its own budget a walk
#: may spend waiting for its turn (0 = never waits). See ``deploy_evidence_kept_verdict`` and ``deploy_evidence_turn``.
DEFAULT_KEPT_VERDICT_MINUTES = 60
DEFAULT_WALK_WAIT_SHARE_PERCENT = 50
#: The most of its budget a walk may spend waiting: the rest is what it walks with.
HIGHEST_WALK_WAIT_SHARE_PERCENT = 90
#: ``deploy_evidence.partition_fence`` values, the default first.
FENCE_MODES = ("assignment", "blob")


class EvidenceConfigError(RuntimeError):
    """The rendered config is missing, malformed, or from another schema version."""


@dataclass(frozen=True)
class EvidenceConfig:
    """The rendered ``deploy_evidence:`` policy (see the group README for each key)."""

    repo: str
    github_login: str
    state_dir: str
    branch: str
    required_jobs: tuple[str, ...]
    evidence_workflows: tuple[str, ...]
    shard_lanes: tuple[str, ...]
    producer_workflow: str
    proof_ttl_hours: int
    phase0_budget_seconds: int
    quality_job: str
    quality_workflow: str
    quality_tag_prefix: str
    #: Main CI's exact-SHA dispatch input; empty = no quality-only run can be dispatched.
    quality_sha_input: str
    #: The quality run's name, ``{sha}`` = the SHA it tested (hstack#3339). The defaults equal
    #: ``hstack.deploy_evidence_policy``'s; ``load`` still requires both keys in the rendered file.
    quality_run_title: str = "Main CI — quality on {sha}"
    #: The run events whose quality runs count.
    quality_run_events: tuple[str, ...] = ("workflow_dispatch",)
    partition_paths: tuple[str, ...] = ()
    #: ``partition_paths`` entries that only take tests OFF the lanes; see ``deploy_evidence_partition``.
    fast_platform: bool = True
    subtractive_paths: tuple[str, ...] = ()
    #: ``assignment`` (OPERATOR RULING 2026-11-09, a digest of the partition) or ``blob``; see
    #: ``deploy_evidence_partition``.
    partition_fence: str = "assignment"
    by_hand_statuses: tuple[str, ...] = ()
    #: ``(workflow, caller job)`` pairs: runs of ``workflow`` CALL the producer through that job, so their
    #: ``<caller job> / <shard>`` jobs are shard proofs too (``deploy_evidence_shards``).
    shard_callers: tuple[tuple[str, str], ...] = ()
    #: Where the conditional-GET cache lives (hstack#4324); empty = ``<state_dir>/gh-etag-cache``.
    etag_cache_dir: str = ""
    #: The longest a rate-limited read waits for GitHub's ``Retry-After`` / reset (0 = never wait, fail loud).
    rate_limit_max_wait_seconds: int = DEFAULT_RATE_LIMIT_MAX_WAIT_SECONDS
    #: The most first-parent commits ``newest_green_quality_sha`` walks from the tip (``--limit`` overrides it).
    newest_green_scan_limit: int = DEFAULT_NEWEST_GREEN_SCAN_LIMIT
    #: The longest a green shard verdict is used again for its commit (0 = walk every time).
    kept_verdict_minutes: int = DEFAULT_KEPT_VERDICT_MINUTES
    #: The part of its own budget, in percent, that a walk may wait for another one (0 = no walk waits).
    walk_wait_share_percent: int = DEFAULT_WALK_WAIT_SHARE_PERCENT

    @property
    def state_path(self) -> Path:
        """``state_dir`` with ``~`` expanded where it is USED (never at render time)."""

        return Path(os.path.expanduser(self.state_dir))

    @property
    def etag_cache_path(self) -> Path:
        """``etag_cache_dir`` (``~`` expanded where it is used), else a ``gh-etag-cache`` folder of ``state_dir``."""

        if self.etag_cache_dir:
            return Path(os.path.expanduser(self.etag_cache_dir))
        return self.state_path / DEFAULT_ETAG_CACHE_NAME


def _read_json(path: Path) -> dict[str, object]:
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise EvidenceConfigError(
            f"cannot read the deploy-evidence config {path}: {exc}. It is written by `hstack sync` "
            "with `templates.deploy_evidence: true`."
        ) from exc
    except json.JSONDecodeError as exc:
        raise EvidenceConfigError(f"{path} is not JSON: {exc}. Re-run `hstack sync`.") from exc
    if not isinstance(payload, dict):
        raise EvidenceConfigError(f"{path}: top level must be an object, got {type(payload).__name__}")
    return {str(key): value for key, value in payload.items()}


def _field(payload: dict[str, object], key: str, kind: type, path: Path) -> object:
    if key not in payload:
        raise EvidenceConfigError(f"{path} has no {key!r} — it was rendered by an older hstack. Re-run `hstack sync`.")
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, kind):
        raise EvidenceConfigError(f"{path}: {key!r} must be a {kind.__name__}, got {value!r}")
    return value


def _text(payload: dict[str, object], key: str, path: Path) -> str:
    return str(_field(payload, key, str, path))


def _number(payload: dict[str, object], key: str, path: Path) -> int:
    value = _field(payload, key, int, path)
    assert isinstance(value, int)
    return value


def _names(payload: dict[str, object], key: str, path: Path) -> tuple[str, ...]:
    value = _field(payload, key, list, path)
    assert isinstance(value, list)
    if not all(isinstance(item, str) and item for item in value):
        raise EvidenceConfigError(f"{path}: {key!r} must be a list of non-empty strings, got {value!r}")
    return tuple(str(item) for item in value)


def _callers(payload: dict[str, object], key: str, path: Path) -> tuple[tuple[str, str], ...]:
    value = _field(payload, key, dict, path)
    assert isinstance(value, dict)
    if not all(isinstance(k, str) and k and isinstance(v, str) and v for k, v in value.items()):
        raise EvidenceConfigError(f"{path}: {key!r} must map workflow file names to caller job names, got {value!r}")
    return tuple(sorted((str(k), str(v)) for k, v in value.items()))


def load(path: Path = CONFIG_PATH) -> EvidenceConfig:
    """The rendered policy at ``path``; any defect raises :class:`EvidenceConfigError`."""

    payload = _read_json(path)
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise EvidenceConfigError(
            f"{path}: schema_version {payload.get('schema_version')!r} is not {SCHEMA_VERSION}; the scripts and "
            "the rendered config come from different hstack versions. Re-run `hstack sync`."
        )
    config = EvidenceConfig(
        repo=_text(payload, "repo", path), github_login=_text(payload, "github_login", path),
        fast_platform=rule_bool(payload, path), partition_fence=fence_mode(payload, path),
        state_dir=_text(payload, "state_dir", path), branch=_text(payload, "branch", path),
        required_jobs=_names(payload, "required_jobs", path), shard_lanes=_names(payload, "shard_lanes", path),
        evidence_workflows=_names(payload, "evidence_workflows", path),
        **proof_paths(payload, path),
        shard_callers=_callers(payload, "shard_callers", path),
        producer_workflow=_text(payload, "producer_workflow", path),
        proof_ttl_hours=_number(payload, "proof_ttl_hours", path),
        phase0_budget_seconds=_number(payload, "phase0_budget_seconds", path),
        quality_job=_text(payload, "quality_job", path), quality_workflow=_text(payload, "quality_workflow", path),
        quality_tag_prefix=_text(payload, "quality_tag_prefix", path),
        quality_sha_input=_text(payload, "quality_sha_input", path),
        quality_run_title=_text(payload, "quality_run_title", path),
        quality_run_events=_names(payload, "quality_run_events", path),
        etag_cache_dir=_text(payload, "etag_cache_dir", path) if "etag_cache_dir" in payload else "",
        rate_limit_max_wait_seconds=rate_limit_wait(payload, path), walk_wait_share_percent=wait_share(payload, path),
        newest_green_scan_limit=scan_limit(payload, path), kept_verdict_minutes=kept_minutes(payload, path),
    )
    _require_proof_contract(config, path)
    return config


def _require_proof_contract(config: EvidenceConfig, path: Path) -> None:
    """Reject a rendered contract that cannot identify exact gates or partition inputs."""
    if config.quality_run_title.count("{sha}") != 1 or not config.quality_run_events:
        raise EvidenceConfigError(
            f"{path}: 'quality_run_title' must name {{sha}} exactly once and 'quality_run_events' must be "
            f"non-empty; got {config.quality_run_title!r} and {list(config.quality_run_events)!r}"
        )
    if not config.required_jobs:
        raise EvidenceConfigError(f"{path}: 'required_jobs' is empty; at least the exact-SHA gate must be named")
    if config.shard_lanes and not config.partition_paths:
        raise EvidenceConfigError(f"{path}: 'partition_paths' must name the target's shard-defining files")
    for name in config.partition_paths:
        if name.startswith("/") or any(part in ("", ".", "..") for part in name.split("/")):
            raise EvidenceConfigError(f"{path}: partition_paths contains a non-relative file path: {name!r}")
    stray = sorted(set(config.subtractive_paths) - set(config.partition_paths))
    if stray:
        raise EvidenceConfigError(f"{path}: 'subtractive_paths' must name 'partition_paths' entries; got {stray}")


def rate_limit_wait(payload: dict[str, object], path: Path) -> int:
    """The optional rate-limit wait cap; an omitted key is the default, a negative or malformed one refuses."""

    if "rate_limit_max_wait_seconds" not in payload:
        return DEFAULT_RATE_LIMIT_MAX_WAIT_SECONDS
    wait = _number(payload, "rate_limit_max_wait_seconds", path)
    if wait < 0:
        raise EvidenceConfigError(f"{path}: 'rate_limit_max_wait_seconds' must be >= 0, got {wait}")
    return wait


def scan_limit(payload: dict[str, object], path: Path) -> int:
    """The optional newest-green walk length; an omitted key is the default, a value below 1 refuses."""

    if "newest_green_scan_limit" not in payload:
        return DEFAULT_NEWEST_GREEN_SCAN_LIMIT
    limit = _number(payload, "newest_green_scan_limit", path)
    if limit < 1:
        raise EvidenceConfigError(f"{path}: 'newest_green_scan_limit' must be >= 1, got {limit}")
    return limit


def kept_minutes(payload: dict[str, object], path: Path) -> int:
    """The optional life of a kept verdict; an omitted key is the default, a negative or malformed one refuses."""

    if "kept_verdict_minutes" not in payload:
        return DEFAULT_KEPT_VERDICT_MINUTES
    minutes = _number(payload, "kept_verdict_minutes", path)
    if minutes < 0:
        raise EvidenceConfigError(f"{path}: 'kept_verdict_minutes' must be >= 0, got {minutes}")
    return minutes


def wait_share(payload: dict[str, object], path: Path) -> int:
    """The optional share of its budget a walk may wait; an omitted key is the default, one out of range refuses."""

    if "walk_wait_share_percent" not in payload:
        return DEFAULT_WALK_WAIT_SHARE_PERCENT
    share = _number(payload, "walk_wait_share_percent", path)
    if not 0 <= share <= HIGHEST_WALK_WAIT_SHARE_PERCENT:
        raise EvidenceConfigError(f"{path}: 'walk_wait_share_percent' must be from 0 to "
                                  f"{HIGHEST_WALK_WAIT_SHARE_PERCENT}, got {share}")
    return share


def rule_bool(payload: dict[str, object], path: Path) -> bool:
    """An omitted rule is on, including older rendered configs; malformed values refuse."""
    value = payload.get("fast_platform", True)
    if not isinstance(value, bool):
        raise EvidenceConfigError(f"{path}: fast_platform must be a boolean; got {value!r}")
    return value


def fence_mode(payload: dict[str, object], path: Path) -> str:
    """The partition fence; omitted (an older rendered config) is ``assignment``, anything else refuses."""
    value = payload.get("partition_fence", "assignment")
    if value not in FENCE_MODES:
        raise EvidenceConfigError(f"{path}: partition_fence must be one of {list(FENCE_MODES)}; got {value!r}")
    return str(value)


def proof_paths(payload: dict[str, object], path: Path) -> dict[str, tuple[str, ...]]:
    """The configured proof inputs and exact-commit status contexts."""
    return {key: _names(payload, key, path) for key in ("partition_paths", "subtractive_paths", "by_hand_statuses")}
