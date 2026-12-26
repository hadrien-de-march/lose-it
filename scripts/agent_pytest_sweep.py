#!/usr/bin/env python3
"""Remove the scratch tags (``refs/tags/agent-pytest/<sha7>-<request id>``) that ``gated-pytest.sh --remote`` leaked.

Each request deletes its own tag once its run is over. A client that is killed, whose deletion fails, or that left alone
a run it could not read, leaves its tag behind: the reference consumer found 315 of them after four weeks. Ported from
its ``pytest_offload_sweep.py`` (loseit-reference-2026-12/n2). A tag is deleted only when it is PROVEN finished:

* this host first SAW it (``git ls-remote``, recorded in a ledger) at least MIN_AGE_SECONDS ago, longer than any request
  lives: its slot wait, its start deadline and its finish deadline together;
* no LIVE agent-pytest run (queued, waiting, requested, pending, in progress) names its request id. A listing that
  cannot be read, or a live run whose title names no request yet, proves nothing: the sweep deletes nothing;
* no reservation slot and no queue entry names its commit.

The deletion is a compare-and-delete (``--force-with-lease=<ref>:<oid>``) queued on the host's scratch-push lock. At
most MAX_DELETES tags go per sweep, and a host sweeps a repository at most once per SWEEP_INTERVAL_SECONDS. A tag whose
name carries no request id is not this route's and is never deleted.

``gated-pytest.sh --remote`` sweeps after printing its result, unless ``agent_pytest.sweep_scratch_tags`` is false in
``.hstack.yaml``; a sweep never changes that command's exit status. By hand:

    python3 scripts/agent_pytest_sweep.py [--now] [--dry-run]

Exit status: 0 done or skipped, 1 refused, or git refused a deletion (nothing more deleted).
Guard tests: tests/test_agent_pytest_sweep.py
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_pytest_github import (  # noqa: E402
    QUEUED_STATES,
    TITLE_WORD,
    WORKFLOW,
    RemoteRefusal,
    checked,
    gh_repo,
    push_lock_path,
    push_slot,
    run_cmd,
    say,
)
from agent_pytest_slots import (  # noqa: E402
    CappedRunner,
    Lane,
    epoch_of,
    iso,
    list_destination,
    push_destination,
    push_detail,
)
from agent_pytest_url import scrubbed  # noqa: E402

SCRATCH_PREFIX = "refs/tags/agent-pytest/"
#: The slots and the queue entries: each points at an owner object, whose peeled line (``^{}``) names a commit.
RESERVATION_PATTERNS = ("refs/tags/agent-pytest-slot/*", "refs/tags/agent-pytest-queue/*")
LIVE_STATES = tuple(sorted(QUEUED_STATES | {"in_progress"}))
#: ``<sha7>-`` then the request id, ``secrets.token_hex(6)`` in ``agent_pytest_remote.dispatch_and_collect``.
REQUEST_ID = re.compile(r"[0-9a-f]{7,40}-(?P<request>[0-9a-f]{12})")
OID = re.compile(r"[0-9a-f]{40,64}")
#: Over a request's longest life: 15 min for a slot, at most 60 min for a runner (the ceiling of
#: ``agent_pytest.start_deadline_minutes``) and 40 min to finish. tests/test_agent_pytest_sweep.py adds them up.
MIN_AGE_SECONDS = 2 * 3600
#: UNVALIDATED (donor): one sweep an hour costs one ``git ls-remote`` and, with a candidate, five run listings.
SWEEP_INTERVAL_SECONDS = 3600
MAX_DELETES = 100
RUNS_PER_PAGE = 100
#: What a sweep may refuse with; anything else is a defect of this module and is not hidden.
SWEEP_ERRORS = (RemoteRefusal, OSError, ValueError, KeyError, TypeError)


@dataclass(frozen=True)
class Listing:
    """What origin's push destination holds now: each scratch tag with the commit it names, and the reserved commits."""

    tags: dict[str, str]
    reserved: frozenset[str]


def ledger_path(run: CappedRunner, root: Path) -> Path:
    """This repository's ledger, beside the host's scratch-push lock. It is named by a digest of origin's push URL,
    where the tags are listed (two repositories may fetch from one mirror), without its credential, which may change or
    come from a helper instead: no trace of it stays, so both spellings name one ledger."""
    url = scrubbed(push_destination(run, root, "the scratch-tag sweep's ledger")).replace("[redacted]@", "", 1)
    return push_lock_path().parent / f"agent-pytest-sweep-{hashlib.sha256(url.encode()).hexdigest()[:16]}.json"


def list_origin(run: CappedRunner, root: Path) -> Listing:
    """Every scratch tag and every reserved commit, from ONE ``git ls-remote`` where the tags were pushed (a fetch
    mirror may list neither); an unreadable line refuses."""
    what = "listing the agent-pytest scratch tags and reservations on origin"
    out = list_destination(run, root, f"{SCRATCH_PREFIX}*", *RESERVATION_PATTERNS)
    tags: dict[str, str] = {}
    reserved: set[str] = set()
    for line in out.splitlines():
        oid, tab, name = line.partition("\t")
        if not tab or not OID.fullmatch(oid) or not name.startswith("refs/tags/agent-pytest"):
            raise RemoteRefusal(f"{what}: unreadable line {line[:200]!r}")
        if not name.startswith(SCRATCH_PREFIX):
            reserved.add(oid)
        elif not name.endswith("^{}"):
            tags[name] = oid
    return Listing(tags, frozenset(reserved))


def ssh_host(run: CappedRunner, root: Path, alias: str) -> str:
    """The host an ssh URL's ``alias`` (``host``, or ``user@host``: the config may match on the user) stands for in
    this user's ssh config, which git's own push follows."""
    what = f"resolving the ssh host {alias}"
    for line in checked(run, ["ssh", "-G", alias], root, what).splitlines():
        key, _, host = line.partition(" ")
        if key.lower() == "hostname" and host.strip():  # GitHub also answers ssh on port 443, under its own name
            return "github.com" if host.strip().casefold() == "ssh.github.com" else host.strip()
    raise RemoteRefusal(f"{what}: `ssh -G` names no hostname")


def pushed_repo(run: CappedRunner, root: Path, url: str) -> str:
    """``host/owner/name`` of a push URL in its https, ssh or scp form; empty for one that names no host (a
    path), or an ssh one with a password."""
    scheme, mark, rest = url.partition("://")
    place, _, path = rest.partition("/") if mark else url.partition(":")
    user, at, address = place.rpartition("@")
    host = address.partition(":")[0]
    if not host or "/" in place or host.startswith("-"):
        return ""
    if not mark or scheme.lower() == "ssh":
        if user.startswith("-") or ":" in user:
            return ""
        host = ssh_host(run, root, f"{user}{at}{host}")
    return f"{host}/{path.strip('/').removesuffix('.git')}".casefold()


def swept_repo(run: CappedRunner, root: Path) -> str:
    """The GitHub repository whose live runs decide, once it is proven to be the one origin PUSHES to, where the tags
    are. ``gh repo view`` picks its repository by its own rules (a fork's parent, the fetch URL), and another
    repository's runs, one of the same name on another host included, say nothing about these tags. So the API that
    lists the runs says where its repository is: another host or name than the push URL's refuses."""
    what = "matching the live runs to the scratch tags"
    url = push_destination(run, root, what)
    repo = gh_repo(run, root)[0]
    answered = checked(run, ["gh", "api", f"repos/{repo}", "--jq", ".html_url"], root, what).strip()
    pushed = pushed_repo(run, root, url)
    if not pushed or pushed != answered.partition("://")[2].casefold():
        raise RemoteRefusal(f"{what}: origin pushes to {scrubbed(url)}, but the runs are those of {answered or repo}, "
                            "which prove nothing about those tags; point both at one repository (`gh repo "
                            "set-default`, or the push URL)")
    return repo


def request_of(ref: str) -> str | None:
    """The request id a scratch tag's name ends with; None when it carries none (not this route's tag)."""
    found = REQUEST_ID.fullmatch(ref.removeprefix(SCRATCH_PREFIX))
    return found.group("request") if found else None


def run_request(run: dict[str, object], now: float) -> str | None:
    """The request a live run names. One whose title names none (GitHub's placeholder) is ignored only when it was
    created MIN_AGE_SECONDS ago or more, since no request lives that long; a younger one may be anybody's."""
    words = str(run.get("display_title", "")).split()
    if len(words) == 3 and words[0] == TITLE_WORD:
        return words[1]
    created = epoch_of(str(run.get("created_at")))
    if now - created >= MIN_AGE_SECONDS:
        return None
    raise RemoteRefusal(f"live run {run.get('id')} created {iso(created)} is titled {run.get('display_title')!r}: its "
                        "request is unknown, so no scratch tag is proven finished")


def live_requests(lane: Lane, now: float) -> frozenset[str]:
    """The request id of every agent-pytest run not yet completed; raises when a listing or a title cannot prove it."""
    live: set[str] = set()
    for state in LIVE_STATES:
        path = f"repos/{lane.repo}/actions/workflows/{WORKFLOW}/runs?status={state}&per_page={RUNS_PER_PAGE}"
        answer = json.loads(checked(lane.run, ["gh", "api", path], lane.root, f"listing the {state} agent-pytest runs"))
        total, runs = int(answer["total_count"]), answer["workflow_runs"]
        if total > len(runs):
            raise RemoteRefusal(f"GitHub counts {total} {state} agent-pytest runs and listed {len(runs)}")
        live.update(filter(None, (run_request(run, now) for run in runs)))
    return frozenset(live)


def seen_times(ledger: dict[str, object], listing: Listing, now: float) -> dict[str, float]:
    """When this host first saw each listed tag (a new tag: now; a tag that is gone is dropped)."""
    known = ledger.get("first_seen", {})
    if not isinstance(known, dict):
        raise ValueError(f"the sweep ledger's first_seen is a {type(known).__name__}, not a mapping")
    return {ref: float(known.get(ref, now)) for ref in listing.tags}


def recorded_ahead(ledger: dict[str, object], first_seen: dict[str, float], now: float) -> list[float]:
    """The times on record after *now*, sorted: the clock ran ahead then, or is behind now. One comes in each time the
    clock falls back, and one goes when it has passed."""
    held = ledger.get("ahead", [])
    if not isinstance(held, list):
        raise ValueError(f"the sweep ledger's ahead is a {type(held).__name__}, not a list")
    latest = max(float(str(ledger.get("last_sweep", 0.0))), 0.0, *first_seen.values())
    return sorted({time for time in (*map(float, held), latest) if time > now})


def aged(first_seen: dict[str, float], listing: Listing, now: float) -> dict[str, str]:
    """The listed tags first seen MIN_AGE_SECONDS ago or more that name a request and whose commit is not reserved."""
    return {ref: oid for ref, oid in sorted(listing.tags.items())
            if now - first_seen[ref] >= MIN_AGE_SECONDS and request_of(ref) and oid not in listing.reserved}


def delete_tags(lane: Lane, tags: dict[str, str]) -> list[str]:
    """Compare-and-delete ``tags`` in ONE ``git push``; what went. Raises when git refused any of them, naming each
    and git's own words; the others are gone."""
    what = f"deleting {len(tags)} leaked scratch tags"
    leases = [f"--force-with-lease={ref}:{oid}" for ref, oid in tags.items()]
    with push_slot(what):
        try:
            proc = lane.run(["git", "push", "--porcelain", "origin", *leases, *(f":{ref}" for ref in tags)], lane.root)
        except subprocess.TimeoutExpired as exc:
            raise RemoteRefusal(f"{what} timed out after {exc.timeout} s") from None
    lines = proc.stdout.splitlines()
    refused = [line.strip() for line in lines if line.startswith("!")]
    deleted = sum(line.startswith("-\t") for line in lines)
    if proc.returncode != 0 or refused:
        raise RemoteRefusal(f"{what} exited {proc.returncode}, deleted {deleted} of {len(tags)}; not deleted: "
                            f"{'; '.join(refused) or '(git named none)'}; git said: {push_detail(proc)}")
    return [f"deleted {deleted} of {len(tags)}"]


def delete_proven(lane: Lane, candidates: dict[str, str], now: float, dry_run: bool) -> list[str]:
    """Delete the candidates whose request has no live run, at most MAX_DELETES of them."""
    live = live_requests(lane, now)
    proven = [(ref, oid) for ref, oid in candidates.items() if request_of(ref) not in live]
    lines = [f"{len(proven)} of them with no live run"]
    if proven and not dry_run:
        lines += delete_tags(lane, dict(proven[:MAX_DELETES]))
    return lines


@contextmanager
def locked_ledger(path: Path) -> Iterator[dict[str, object] | None]:
    """The ledger under an exclusive lock (None while another sweep holds it), written back atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "w", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:  # ``sweep`` says "skipped", naming the lock
            yield None
            return
        ledger = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if not isinstance(ledger, dict):
            raise ValueError(f"the sweep ledger {path} is not a JSON object")
        yield ledger
        temp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps(ledger, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(temp, path)


def sweep(run: CappedRunner, root: Path, wall: Callable[[], float], *, now_anyway: bool = False,
          dry_run: bool = False) -> list[str]:
    """One bounded sweep; what it did, line by line. Raises one of SWEEP_ERRORS when a read proves nothing. The ages
    are recorded before the run listings, so a sweep those refuse waits its hour like any other."""
    path, now = ledger_path(run, root), wall()
    with locked_ledger(path) as ledger:
        if ledger is None:
            return [f"another sweep holds {path}.lock: skipped"]
        last = float(str(ledger.get("last_sweep", 0.0)))
        # A last sweep after now came from a clock that ran ahead, or this one is behind: it holds nothing back.
        if not now_anyway and 0 <= now - last < SWEEP_INTERVAL_SECONDS:
            return [f"last sweep at {iso(last)}, under {SWEEP_INTERVAL_SECONDS} s ago: skipped"]
        listing = list_origin(run, root)
        first_seen = seen_times(ledger, listing, now)
        ahead = recorded_ahead(ledger, first_seen, now)
        jumped = ahead != ledger.get("ahead", [])
        if jumped:  # an age between two clocks proves nothing: each starts again, now and when such a time has passed
            first_seen = dict.fromkeys(listing.tags, now)
        if not dry_run:
            ledger.update(first_seen=first_seen, last_sweep=now, ahead=ahead)
    candidates = aged(first_seen, listing, now)
    lines = [f"{len(listing.tags)} scratch tags listed, {len(candidates)} past {MIN_AGE_SECONDS} s and not reserved"]
    if jumped:
        lines.append(f"WARNING: this host's clock jumped (it is {iso(now)}, {path} held "
                     f"{iso(ahead[-1]) if ahead else 'a later time that has passed'}): every tag's age starts again")
    if candidates:
        lines += delete_proven(Lane(run, root, swept_repo(run, root), wall), candidates, now, dry_run)
    return lines


def sweep_after_request(run: CappedRunner, root: Path, wall: Callable[[], float]) -> None:
    """The sweep a finished request makes: a failure is said with its cause and never changes that request's status."""
    try:
        for line in sweep(run, root, wall):
            say(f"scratch-tag sweep: {line}")
    except SWEEP_ERRORS as exc:
        say(f"ERROR: scratch-tag sweep refused, nothing more deleted: {exc}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--now", action="store_true", help="ignore the hourly throttle")
    parser.add_argument("--dry-run", action="store_true", help="list and prove; delete nothing, record nothing")
    known = parser.parse_args(argv)
    try:
        top = checked(run_cmd, ["git", "rev-parse", "--show-toplevel"], Path.cwd(), "finding the repository").strip()
        lines = sweep(run_cmd, Path(top), time.time, now_anyway=known.now, dry_run=known.dry_run)
    except SWEEP_ERRORS as exc:
        say(f"ERROR: scratch-tag sweep refused, nothing more deleted: {exc}")
        return 1
    for line in lines:
        say(f"scratch-tag sweep: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
