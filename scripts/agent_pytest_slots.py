#!/usr/bin/env python3
"""Repository-wide reservation slots of ``gated-pytest.sh --remote``: at most N exact-commit runs at once.

Ported from the reference consumer's ``pytest_offload_slots.py`` (qtp-reference-2026-12/b8b, part 1). Without it,
every agent's remote run dispatched at once and they all competed for the same runner pool.

A reservation is a tag ref ``refs/tags/agent-pytest-slot/<n>`` (n in 1..N, N = ``agent_pytest.max_concurrent``)
pointing at an OWNER object: an annotated tag object whose message names the request (``request_id``, ``sha``)
and whose tagger date GitHub stamps with its own clock. The contract, as in the donor:

- Acquire BEFORE the dispatch: ``POST git/refs`` creates the slot ref atomically; "Reference already exists" is the
  only answer read as contention, any other failure refuses the request (nothing is dispatched).
- Look before creating: each pass reads every slot ref in ONE ``git/matching-refs`` GET and sends a create only for
  a slot that listing shows free or that a proven reclaim just freed. A listing that cannot be read refuses.
- The holder sends no dispatch at or after ``created + DISPATCH_CUTOFF_SECONDS``.
- Release only with PROOF, as a compare-and-delete (``git push --force-with-lease=<ref>:<owner>``), so a slot that
  is no longer this owner's is never freed. The holder releases once its run read ``completed``, or when it never
  sent the dispatch. A STALE reservation (its holder died) is reclaimed by any acquirer once a bounded listing of
  the runs created in the window the request could dispatch in shows its run completed or, read after that window
  closed, shows no run for it. Age alone never frees a slot: a run still in flight keeps it.

The FIFO order among waiters is ``agent_pytest_queue``'s; the waiters of one machine read the slots one at a time
(``agent_pytest_line``). Guard tests: tests/test_agent_pytest_slots.py
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from agent_pytest_github import WORKFLOW, RemoteRefusal, Runner, checked, push_slot, say
from agent_pytest_shared_runs import recent_runs
from agent_pytest_url import scrubbed

SLOT_REF_PREFIX = "refs/tags/agent-pytest-slot/"
#: One prefix lists the slot refs AND the queue refs (``agent_pytest_queue``) in one read; the scratch tags
#: ``agent-pytest/<sha7>-<nonce>`` do not match it.
RESERVATION_PREFIX = "refs/tags/agent-pytest-"
LISTING = f"git/matching-refs/{RESERVATION_PREFIX.removeprefix('refs/')}"
OWNER_TAG = "agent-pytest-slot"
#: PROVENANCE (reference consumer, MAX_RESERVATIONS, 2026-11-30): 67 of 127 capacity refusals were a wait for one of
#: 3 slots with ~10 builders; six bound the lane. Overridden by ``agent_pytest.max_concurrent``.
DEFAULT_MAX_CONCURRENT = 6
#: A holder sends no dispatch after its owner's creation plus this, so a reclaimer can bound every holder's dispatch
#: window. It is also the longest slot wait (``agent_pytest_remote.SLOT_WAIT_SECONDS``).
DISPATCH_CUTOFF_SECONDS = 900
#: The dispatch request's own timeout (``agent_pytest_github.GH_TIMEOUT_SECONDS``).
DISPATCH_GRACE_SECONDS = 60
#: UNVALIDATED (donor): the skew between a holder's clock and GitHub's, plus the run listing's lag.
SKEW_SECONDS = 120
LISTING_PAGES = 5
RUNS_PER_PAGE = 100
EXISTS = "Reference already exists"
#: A just-created slot ref is read this many times, this far apart, before an invisible claim is refused: git can
#: trail the REST create for a moment (the reverse of hstack#6320's lag).
CLAIM_READS = 3
CLAIM_READ_PAUSE_SECONDS = 2.0


#: The other requests of this machine's waiting line, by request id: those that wait, and those that wait no more.
Machine = tuple[frozenset[str], frozenset[str]]
NOBODY: Machine = (frozenset(), frozenset())


class NoSlotInTime(RemoteRefusal):
    """No slot came free within the slot wait: a retry of the same work may take its place in the line back."""


class CappedRunner(Protocol):
    """A ``Runner`` whose caller may shorten a command's own timeout (the slot scan's deadline)."""

    def __call__(self, argv: list[str], cwd: Path, timeout: float | None = None,
                 ) -> subprocess.CompletedProcess[str]: ...


def _call(run: Runner, argv: list[str], cwd: Path, what: str) -> subprocess.CompletedProcess[str]:
    try:
        return run(argv, cwd)
    except (OSError, subprocess.TimeoutExpired) as exc:  # argv may hold a credential-bearing push URL (#6729)
        raise RemoteRefusal(f"{what}: `{scrubbed(' '.join(argv[:4]))} ...` could not run: {scrubbed(str(exc))}"
                            ) from None


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_of(stamp: str) -> float:
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


@dataclass(frozen=True)
class Owner:
    """What a slot ref points at: the owner object ``oid``, its request and commit, and GitHub's creation time."""

    oid: str
    request_id: str
    sha: str
    created: float

    def dispatch_cutoff(self) -> float:
        return self.created + DISPATCH_CUTOFF_SECONDS

    def window(self) -> tuple[float, float]:
        """Every run this request could have created was created inside this window."""
        return self.created - SKEW_SECONDS, self.dispatch_cutoff() + DISPATCH_GRACE_SECONDS + SKEW_SECONDS

    def describe(self) -> str:
        return f"request {self.request_id} (commit {self.sha[:12]}, since {iso(self.created)})"


@dataclass
class Reservation:
    """A held slot; ``sent`` once the dispatch request goes out, ``terminal`` once the run read ``completed``,
    ``cancelled`` once GitHub accepted its cancellation; ``queued`` names the holder's own queue entry while its delete
    failed (``agent_pytest_queue.give_back``)."""

    ref: str
    owner: Owner
    sent: bool = False
    terminal: bool = False
    queued: str | None = None
    cancelled: bool = False

    @property
    def run_needs_tag(self) -> bool:
        """The one rule for the scratch tag: a dispatch went out, and its run is not known to be absent (``sent`` is
        then False again), completed or cancelled. It reads what happened, never the exception that ended the request:
        a failed write to a closed terminal can replace that one."""
        return self.sent and not (self.terminal or self.cancelled)


@dataclass(frozen=True)
class Lane:
    """Where the reservations live: the runner, the checkout, the GitHub repo, the wall clock and N. ``machine`` tells
    who else is in this machine's line (``agent_pytest_line``), ``owners`` holds the owner objects already read."""

    run: CappedRunner
    root: Path
    repo: str
    wall: Callable[[], float]
    slots: int = DEFAULT_MAX_CONCURRENT
    pause: Callable[[float], None] = time.sleep
    machine: Callable[[], Machine] = field(default=lambda: NOBODY)
    owners: dict[str, Owner] = field(default_factory=dict)


def owner_from(answer: dict[str, object]) -> Owner:
    tagger, oid, message = answer.get("tagger"), answer.get("sha"), answer.get("message")
    stamp = tagger.get("date") if isinstance(tagger, dict) else None
    body = json.loads(message) if isinstance(message, str) else None
    request_id = body.get("request_id") if isinstance(body, dict) else None
    sha = body.get("sha") if isinstance(body, dict) else None
    if not all(isinstance(value, str) and value for value in (oid, stamp, request_id, sha)):
        raise ValueError(f"no sha, tagger.date or request in {json.dumps(answer)[:300]}")
    return Owner(str(oid), str(request_id), str(sha), epoch_of(str(stamp)))


def make_owner(lane: Lane, request_id: str, sha: str) -> Owner:
    """Create this request's owner object (the commit must already be on GitHub: the scratch tag)."""
    what = f"creating the reservation owner object of request {request_id}"
    message = json.dumps({"request_id": request_id, "sha": sha})
    out = checked(lane.run, ["gh", "api", "--method", "POST", f"repos/{lane.repo}/git/tags", "-f", f"tag={OWNER_TAG}",
                             "-f", f"message={message}", "-f", f"object={sha}", "-f", "type=commit"], lane.root, what)
    try:
        owner = owner_from(json.loads(out))
    except (ValueError, AttributeError) as exc:
        raise RemoteRefusal(f"{what}: unreadable answer ({exc})") from exc
    if (owner.request_id, owner.sha) != (request_id, sha):  # the claim is keyed on BOTH (hstack#6722)
        raise RemoteRefusal(f"{what}: GitHub answered the owner of request {owner.request_id} (commit {owner.sha}), "
                            f"not request {request_id} (commit {sha}); not dispatched")
    return owner


def try_create(lane: Lane, ref: str, oid: str) -> bool:
    """Create ``ref`` -> ``oid`` atomically: True when created, False when it already exists; otherwise refuse."""
    argv = ["gh", "api", "--method", "POST", f"repos/{lane.repo}/git/refs", "-f", f"ref={ref}", "-f", f"sha={oid}"]
    proc = _call(lane.run, argv, lane.root, f"reserving {ref}")
    if proc.returncode == 0:
        return True
    if EXISTS in proc.stderr + proc.stdout:
        return False
    detail = (proc.stderr.strip() or proc.stdout.strip())[-400:] or "(no output)"
    raise RemoteRefusal(f"reserving {ref} in {lane.repo} exited {proc.returncode}: {detail}; not dispatched")


def ref_target(lane: Lane, ref: str) -> dict[str, str] | None:
    """What ``ref`` points at on GitHub now (``type``, ``sha``), None when the ref is gone; raises when unreadable."""
    argv = ["gh", "api", f"repos/{lane.repo}/git/ref/{ref.removeprefix('refs/')}"]
    proc = _call(lane.run, argv, lane.root, f"reading {ref}")
    if proc.returncode != 0:
        if "HTTP 404" in proc.stderr + proc.stdout:
            return None
        raise RemoteRefusal(f"reading {ref} exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-300:]}")
    try:
        target = json.loads(proc.stdout)["object"]
        return {"type": str(target["type"]), "sha": str(target["sha"])}
    except (ValueError, KeyError, TypeError) as exc:
        raise RemoteRefusal(f"reading {ref}: unreadable answer ({exc}): {proc.stdout.strip()[:300]}") from exc


def redacted(text: str) -> str:
    """:func:`scrubbed` ``text``, stripped, its last 300 characters."""
    return scrubbed(text).strip()[-300:]


def push_destination(run: Runner, root: Path, ref: str) -> str:
    """origin's ONE push URL: a checkout that fetches from a mirror pushes elsewhere, and a rejected push is judged
    where it was sent (hstack#5796, #6329). Several push URLs, or none, refuse: no single answer exists."""
    proc = _call(run, ["git", "remote", "get-url", "--push", "--all", "origin"], root,
                 f"resolving origin's push destination for {ref}")
    urls = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if proc.returncode != 0 or len(urls) != 1:
        raise RemoteRefusal(f"resolving origin's push destination for {ref}: exit {proc.returncode}, {len(urls)} "
                            f"URL(s), expected one: {redacted(proc.stderr)}")  # the URLs themselves are not shown
    return urls[0]


def list_destination(run: Runner, root: Path, *patterns: str) -> str:
    """``git ls-remote`` of ``patterns`` at origin's push destination (the push's own transport). Origin's fetch URL
    may be a mirror that lacks a tag just pushed, or still lists a deleted one, so it is never read (#6729)."""
    named = " ".join(patterns)
    destination = push_destination(run, root, named)
    proc = _call(run, ["git", "ls-remote", "--", destination, *patterns], root, f"re-reading {named}")
    if proc.returncode != 0:
        raise RemoteRefusal(f"git ls-remote at origin's push destination for {named} exited {proc.returncode}: "
                            f"{redacted(proc.stderr or proc.stdout)}")
    return proc.stdout


def delete_tag(run: Runner, root: Path, tag: str, on_github: bool = True) -> list[str]:
    """Remove the scratch tag ``on_github`` (when origin's push destination lists it) and locally; returns what could
    NOT be removed. The remote removal is a push, queued on the creation's host lock; the reads and the local delete
    are not."""
    ref, what, failures = f"refs/tags/{tag}", f"deleting the scratch tag {tag}", list[str]()
    remote, local = ["git", "push", "origin", f":{ref}"], ["git", "tag", "-d", tag]
    if on_github:
        try:
            if list_destination(run, root, ref).strip():
                with push_slot(what):
                    checked(run, remote, root, what)
        except RemoteRefusal as exc:
            failures.append(f"{exc} (fix the cause; `python3 scripts/agent_pytest_sweep.py --now` then removes the "
                            "tag, once it is old enough to be proven finished)")  # never a push past the one-URL check
    try:
        if checked(run, ["git", "tag", "--list", tag], root, f"looking for the scratch tag {tag}").strip():
            checked(run, local, root, what)
    except RemoteRefusal as exc:
        failures.append(f"{exc} (retry: {' '.join(local)})")
    return failures


def git_ref_oid(lane: Lane, ref: str) -> str | None:
    """What ``ref`` points at now at origin's push destination (:func:`list_destination`), None when gone. REST lags
    the git ref, so a decision about a rejected push never reads it (hstack#6320)."""
    for line in list_destination(lane.run, lane.root, ref).splitlines():
        oid, _, name = line.partition("\t")
        if name.strip() == ref and oid.strip():
            return oid.strip()
    return None


def confirm_claim(lane: Lane, ref: str, owner: Owner) -> None:
    """Prove the slot this request just created names ITS owner object (its request id and head SHA) before anything
    is dispatched under it; RemoteRefusal naming both otherwise. Read with git ls-remote, never REST (hstack#6320).
    A shared slot once ran one request's commit for another and reported its failures as the other's (hstack#6722)."""
    seen: str | None = None
    for attempt in range(1, CLAIM_READS + 1):
        seen = git_ref_oid(lane, ref)
        if seen == owner.oid:
            return
        if seen is not None:
            break
        if attempt < CLAIM_READS:
            lane.pause(CLAIM_READ_PAUSE_SECONDS)
    now = f"another owner object, {seen}" if seen else f"nothing after {CLAIM_READS} reads"
    raise RemoteRefusal(f"SLOT CLAIM MISMATCH: {ref} was created for {owner.describe()} (owner object {owner.oid}) "
                        f"but names {now}; this request does not hold it, not dispatched")


def read_owner(lane: Lane, ref: str) -> Owner | None:
    """The owner the slot ref points at, None when the ref is gone; raises when it cannot be proven. The ref is read
    each time; the owner object it names is immutable, so it is read once (``Lane.owners``)."""
    target = ref_target(lane, ref)
    if target is None:
        return None
    if target["type"] != "tag":
        raise RemoteRefusal(f"{ref} points at a {target['type']} {target['sha']}, not an owner object")
    if target["sha"] in lane.owners:
        return lane.owners[target["sha"]]
    out = checked(lane.run, ["gh", "api", f"repos/{lane.repo}/git/tags/{target['sha']}"], lane.root,
                  f"reading {ref}'s owner object")
    try:
        owner = owner_from(json.loads(out))
        if owner.oid != target["sha"]:
            raise ValueError(f"the answer is object {owner.oid}")
        lane.owners[owner.oid] = owner
        return owner
    except (ValueError, AttributeError) as exc:
        raise RemoteRefusal(f"{ref}'s owner object {target['sha']} is unreadable ({exc})") from exc


def runs_in(lane: Lane, since: float, until: float, request_id: str) -> list[dict[str, object]]:
    """Every agent-pytest run created in [since, until], read page by page; a window over the bound refuses. So
    does a listing that ends before GitHub's own count, unless it shows a run of ``request_id``: it may be missing."""
    runs: list[dict[str, object]] = []
    for page in range(1, LISTING_PAGES + 1):
        path = (f"repos/{lane.repo}/actions/workflows/{WORKFLOW}/runs?created={iso(since)}..{iso(until)}"
                f"&per_page={RUNS_PER_PAGE}&page={page}")
        answer = json.loads(checked(lane.run, ["gh", "api", path], lane.root, "listing the agent-pytest runs"))
        total = int(answer["total_count"])
        if total > LISTING_PAGES * RUNS_PER_PAGE:
            raise RemoteRefusal(f"{total} agent-pytest runs created {iso(since)}..{iso(until)}, over the "
                                f"{LISTING_PAGES * RUNS_PER_PAGE}-run listing bound")
        batch = answer["workflow_runs"]
        runs.extend(batch)
        if len(runs) >= total or (not batch and request_runs(runs, request_id)):
            return runs
        if not batch:
            raise RemoteRefusal(f"the agent-pytest run listing {iso(since)}..{iso(until)} ended at {len(runs)} of "
                                f"{total} runs: incomplete")
    raise RemoteRefusal(f"the agent-pytest run listing {iso(since)}..{iso(until)} did not end in {LISTING_PAGES} pages")


def request_runs(runs: list[dict[str, object]], request_id: str) -> list[dict[str, object]]:
    """The runs whose title (``agent-pytest <request_id> <sha>``, the workflow's run-name) names ``request_id``."""
    return [r for r in runs if str(r.get("display_title", "")).split()[1:2] == [request_id]]


def release_proof(lane: Lane, owner: Owner) -> str | None:
    """Why ``owner``'s slot may be freed now, or None while its run may still be in flight. This machine's shared
    listing answers when it shows the request's run; that no run was created is read from the request's own window."""
    since, until = owner.window()
    listed_at = lane.wall()
    mine = request_runs(recent_runs(lane.run, lane.root, lane.repo, iso(since)), owner.request_id)
    mine = mine or request_runs(runs_in(lane, since, until, owner.request_id), owner.request_id)
    if mine:
        live = [r for r in mine if r.get("status") != "completed"]
        return None if live else f"its run {mine[0].get('id')} is completed"
    if listed_at >= until:
        return (f"no run of request {owner.request_id} was created {iso(since)}..{iso(until)} and its holder sends "
                f"no dispatch after {iso(owner.dispatch_cutoff())}")
    return None


def push_detail(proc: subprocess.CompletedProcess[str]) -> str:
    """git's own words on a failed push: the porcelain ``!`` lines (stdout) beside its stderr, URL userinfo
    scrubbed (an origin push URL may carry a token, #6729)."""
    rejected = [line.strip() for line in proc.stdout.splitlines() if line.startswith("!")]
    return scrubbed(" | ".join([*rejected, proc.stderr.strip()])).strip(" |")[-600:] or "(no output)"


def release(lane: Lane, ref: str, owner: Owner) -> bool:
    """Compare-and-delete ``ref`` while it still points at ``owner``: True when deleted, False when it no longer did
    (another owner's now, or already gone: the slot is released all the same, hstack#6279). A rejected delete is
    judged by re-reading the ref with git ls-remote, never by git's wording (the donor reproduced a racing reclaim
    answering "cannot lock ref"). Only a ref that STILL names this owner is retried, once; then it
    refuses with the ref's value."""
    argv = ["git", "push", "--porcelain", "origin", f"--force-with-lease={ref}:{owner.oid}", f":{ref}"]
    what = ""
    for attempt in (1, 2):
        proc = _call(lane.run, argv, lane.root, f"releasing {ref}")
        if proc.returncode == 0:
            return True
        what = (f"releasing {ref} (owner {owner.oid}, request {owner.request_id}) exited {proc.returncode}: "
                f"{push_detail(proc)}")
        try:
            now = git_ref_oid(lane, ref)
        except RemoteRefusal as exc:
            raise RemoteRefusal(f"{what}; whose the slot is now could not be read ({exc})") from exc
        if now != owner.oid:  # git's diagnostic (``what``) is kept in the log even when the release recovers (#6294)
            say(f"{what}; {ref} is {'gone' if now is None else 'another request'} on re-read: "
                f"counted as released for request {owner.request_id}")
            return False
        say(f"{what}; {ref} still names request {owner.request_id} on re-read (attempt {attempt} of 2)")
    raise RemoteRefusal(f"{what}; it still points at that owner ({owner.oid}) after a retry")
