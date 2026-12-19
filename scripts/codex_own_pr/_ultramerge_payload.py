"""Payload validation for owner-scoped ultramerge watch discovery."""

from __future__ import annotations

import json
import logging
import subprocess
from typing import Protocol

logger = logging.getLogger("codex_own_pr.daemon")


class _OwnerResolver(Protocol):
    def __call__(self, head_ref: str, *, repo_root: str) -> str | None: ...


def _decode_payload(raw_stdout: str) -> list[object] | None:
    try:
        prs = json.loads(raw_stdout)
    except json.JSONDecodeError as exc:
        logger.warning(
            "register_ultramerge_overrides: gh pr list output not JSON (%s); "
            "skipping ultramerge auto-registration this poll",
            exc,
        )
        return None
    if not isinstance(prs, list):
        logger.warning(
            "register_ultramerge_overrides: gh pr list returned a "
            "%s, expected a JSON array of PR objects; skipping "
            "ultramerge auto-registration this poll. Payload head: %r",
            type(prs).__name__, str(raw_stdout)[:200],
        )
        return None
    return prs


def parse_result(result: subprocess.CompletedProcess[str], cmd: list[str]) -> list[object] | None:
    raw_stdout = result.stdout or ""
    if raw_stdout.strip() == "":
        logger.warning(
            "register_ultramerge_overrides: gh pr list exited rc=0 with blank "
            "stdout; expected a JSON array of PR objects; cmd=%r stdout=%r. "
            "Skipping ultramerge auto-registration this poll.",
            cmd, raw_stdout[:200],
        )
        return None
    return _decode_payload(raw_stdout)


def _entry_labels(pr: object) -> list[object] | None:
    if not isinstance(pr, dict):
        logger.warning(
            "register_ultramerge_overrides: gh pr list entry is a "
            "%s, expected an object with 'number', 'labels', and "
            "'headRefName'; "
            "skipping this entry. Entry: %r",
            type(pr).__name__, pr,
        )
        return None
    if "number" not in pr or "labels" not in pr or "headRefName" not in pr:
        logger.warning(
            "register_ultramerge_overrides: gh pr list entry is "
            "missing 'number', 'labels', and/or 'headRefName'; skipping this "
            "entry. Entry keys: %r",
            sorted(pr.keys()),
        )
        return None
    labels_value = pr.get("labels")
    if not isinstance(labels_value, list):
        logger.warning(
            "register_ultramerge_overrides: gh pr list entry has a "
            "non-array 'labels' field (%s); skipping this entry. "
            "Entry: %r",
            type(labels_value).__name__, pr,
        )
        return None
    return labels_value


def _has_ultramerge(labels_value: list[object]) -> bool:
    has_ultramerge = False
    for label in labels_value:
        if not isinstance(label, dict) or "name" not in label:
            logger.warning(
                "register_ultramerge_overrides: gh pr list label entry is "
                "malformed; expected an object with 'name'. Skipping this "
                "label. Label: %r",
                label,
            )
            continue
        if str(label["name"]) == "ultramerge":
            has_ultramerge = True
    return has_ultramerge


def labeled_number(pr: object) -> int | None:
    labels = _entry_labels(pr)
    if labels is None or not _has_ultramerge(labels):
        return None
    assert isinstance(pr, dict)
    number_value: object = pr["number"]
    if isinstance(number_value, bool) or not isinstance(
        number_value, int
    ):
        logger.warning(
            "register_ultramerge_overrides: gh pr list entry has a "
            "non-integer 'number' field (%s); expected an integer "
            "PR number. Skipping this entry. Entry: %r",
            type(number_value).__name__, pr,
        )
        return None
    return number_value


def _head_ref(pr: dict[str, object], number_value: int) -> str | None:
    head_ref_value = pr["headRefName"]
    if not isinstance(head_ref_value, str) or not head_ref_value.strip():
        logger.warning(
            "register_ultramerge_overrides: gh pr list entry has an "
            "empty or non-string 'headRefName'; refusing to infer "
            "ownership for PR #%d. Entry: %r",
            number_value,
            pr,
        )
        return None
    return head_ref_value


def same_owner(
    pr: object, number_value: int, repo_root: str, daemon_owner: str,
    owner_scoped: bool, resolve_owner: _OwnerResolver,
) -> bool:
    assert isinstance(pr, dict)
    head_ref_value = _head_ref(pr, number_value)
    if head_ref_value is None:
        return False
    branch_owner = resolve_owner(
        head_ref_value,
        repo_root=repo_root,
    )
    if owner_scoped and branch_owner != daemon_owner:
        logger.warning(
            "cross_agent_pr_skip pr=%d branch_owner=%s "
            "daemon_agent=%s head_ref=%s source=ultramerge_auto_registration",
            number_value,
            branch_owner or "unresolved",
            daemon_owner,
            head_ref_value,
        )
        return False
    return True
