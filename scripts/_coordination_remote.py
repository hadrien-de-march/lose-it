"""Exact-head claim scans with shared Git objects and immutable scan receipts."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from _coordination_git import OID, RemoteListFailure, fragment_tree, prepare_cache, read_blobs, write_receipt

ClaimSnapshots = dict[str, dict[str, dict[str, str]]]


@dataclass(frozen=True)
class ClaimHead:
    number: int
    branch: str
    oid: str


def claim_heads(prs: list[object]) -> tuple[list[ClaimHead], list[int]]:
    heads = []
    forks = []
    for pr in prs:
        if not isinstance(pr, dict) or type(pr.get("number")) is not int or pr["number"] < 1:
            raise RemoteListFailure("coordination_fragments: malformed open-PR record; claim coverage is unknown.")
        if type(pr.get("isCrossRepository")) is not bool:
            raise RemoteListFailure(f"coordination_fragments: missing fork identity for PR #{pr['number']}.")
        if pr["isCrossRepository"]:
            forks.append(pr["number"])
            continue
        branch, oid = pr.get("headRefName"), pr.get("headRefOid")
        if not isinstance(branch, str) or not branch or any(c in branch for c in "\n\r\0"):
            raise RemoteListFailure(f"coordination_fragments: missing branch identity for PR #{pr['number']}.")
        if not isinstance(oid, str) or OID.fullmatch(oid) is None:
            raise RemoteListFailure(f"coordination_fragments: missing immutable head for PR #{pr['number']}.")
        heads.append(ClaimHead(pr["number"], branch, oid))
    if len({head.number for head in heads} | set(forks)) != len(prs):
        raise RemoteListFailure("coordination_fragments: duplicate PR records; claim coverage is unknown.")
    return heads, forks


def _decode_claim(body: bytes, path: str, head: ClaimHead) -> str:
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RemoteListFailure(
            f"coordination_fragments: cannot decode fragment {path} for PR #{head.number} "
            f"branch {head.branch} at {head.oid}: {exc}."
        ) from exc


def _prepare_claim_cache(remote: str, heads: list[ClaimHead]) -> Path:
    try:
        return prepare_cache(remote, [head.oid for head in heads])
    except OSError as exc:
        raise RemoteListFailure(f"coordination_fragments: cannot prepare immutable claim cache: {exc}.") from exc
    except RemoteListFailure as exc:
        scope = ", ".join(f"PR #{head.number} at {head.oid}" for head in heads)
        raise RemoteListFailure(f"coordination_fragments: cannot verify {scope}: {exc}", exc.stderr) from exc


def _snapshots(heads: list[ClaimHead], remote: str) -> tuple[Path, ClaimSnapshots]:
    cache = _prepare_claim_cache(remote, heads)
    trees = {}
    for head in heads:
        if head.oid not in trees:
            try:
                trees[head.oid] = fragment_tree(cache, head.oid)
            except RemoteListFailure as exc:
                raise RemoteListFailure(
                    f"PR #{head.number} ({head.branch}) head {head.oid}: {exc}", exc.stderr
                ) from exc
    bodies = read_blobs(cache, [oid for tree in trees.values() for oid in tree.values()])
    snapshots = {}
    for head in heads:
        snapshots[head.oid] = {path: {"blob": oid, "body": _decode_claim(bodies[oid], path, head)}
                               for path, oid in trees[head.oid].items()}
    return cache, snapshots


def _print_snapshots(heads: list[ClaimHead], snapshots: ClaimSnapshots) -> bool:
    found = False
    for head in heads:
        for path, claim in sorted(snapshots[head.oid].items()):
            first = next((line.strip() for line in claim["body"].splitlines() if line.strip()), "")
            slug = PurePosixPath(path).stem
            print(f"  PR #{head.number} ({head.branch})  {slug}  {first}")
            found = True
    return found


def scan_remote_fragments(repo: str, remote: str, prs: list[object], pr_limit: int) -> tuple[bool, int]:
    heads, forks = claim_heads(prs)
    if not heads:
        return False, len(forks)
    cache, snapshots = _snapshots(heads, remote)
    receipt = {
        "schema": 1, "repo": repo,
        "heads": [{"number": head.number, "branch": head.branch, "oid": head.oid} for head in heads],
        "excluded_forks": forks, "complete": not forks and len(prs) < pr_limit,
        "snapshots": snapshots,
    }
    try:
        path = write_receipt(cache, receipt)
    except OSError as exc:
        raise RemoteListFailure(f"coordination_fragments: cannot write verified scan receipt: {exc}.") from exc
    print(f"coordination_fragments: exact-head scan receipt: {path} (complete={receipt['complete']}).", file=sys.stderr)
    if forks:
        print(
            f"coordination_fragments: {len(forks)} fork PR(s) excluded; full claim coverage is unverified.",
            file=sys.stderr,
        )
    return _print_snapshots(heads, snapshots), len(forks)
