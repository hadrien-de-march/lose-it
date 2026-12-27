"""The git side of ``pr_writer_merge_claim.py``: one ref per pull request on GitHub, read and replaced with plain git.

Every change is a ``git push --force-with-lease=<ref>:<object it replaces>``, which GitHub refuses when the ref names
another object by then: of two routes that start together exactly one wins. It is git and not GitHub's REST interface
because one account's REST allowance is shared by every session and runs empty, and without it no lease could be taken.
The push runs the checkout's own pre-push hook like any other push.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from codex_own_pr import _pwl_config as lease_config
from codex_own_pr._gh_account import PRESET_TOKEN_ENV_VARS

FOLDER = "refs/hstack/merge-holds"
SHARED_MARK = "leases-shared"
#: One git command. A push includes the pre-push hook: 2 s in a checkout of 6,000 refs.
GIT_SECONDS = 45.0
_USERINFO_RE = re.compile(r"(\w+://)[^/@\s]+@")
_FETCH = ("fetch", "--quiet", "--no-tags", "--no-prune", "--no-write-fetch-head", "--no-auto-maintenance",
          "--no-recurse-submodules", "origin")

#: One git command: its arguments, its standard input and its time limit.
Git = Callable[[Sequence[str], str, float], "subprocess.CompletedProcess[str]"]


class ClaimError(RuntimeError):
    """GitHub did not answer a question about a hold: the caller must not merge."""


def _account() -> list[str]:
    """The account of ``$GH_TOKEN`` where one is set, as for every ``gh`` call beside it; else the checkout's own.

    The empty values drop what the checkout would use: ``actions/checkout`` leaves its job's token in a header.
    """
    if not any(os.environ.get(name) for name in PRESET_TOKEN_ENV_VARS):
        return []
    return ["-c", "http.https://github.com/.extraheader=", "-c", "credential.helper=",
            "-c", "credential.helper=!gh auth git-credential"]


def _git(argv: Sequence[str], stdin: str, seconds: float) -> subprocess.CompletedProcess[str]:
    command = ["git", *_account(), *argv]
    try:
        return subprocess.run(command, input=stdin, capture_output=True, text=True, check=False, timeout=seconds,
                              env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        why = f"no answer in {seconds:.0f} s" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        return subprocess.CompletedProcess(command, 124, "", why)


def _said(proc: subprocess.CompletedProcess[str]) -> str:
    text = " ".join(_USERINFO_RE.sub(r"\1", proc.stderr).split())
    return f"(git exit {proc.returncode}): {text[-300:]}"


@dataclass(frozen=True)
class Hold:
    """What one tag object says. ``since`` tells two leases of one machine apart, ``beat`` is the last sign of life."""

    kind: str
    holder: str
    host: str
    since: float
    beat: float
    ttl: float
    #: The lease store it stands in (:func:`store_id`): a machine keeps its store when its host name changes.
    store: str
    tag: str = ""

    def live(self, now: float) -> bool:
        return now - self.beat < self.ttl

    def text(self, now: float) -> str:
        return f"{self.holder} on {self.host} ({self.kind}, last sign of life {max(0, int(now - self.beat))}s ago)"

    def message(self) -> str:
        """``id`` makes each object a new one, so that two routes never write the same."""
        return json.dumps({"kind": self.kind, "holder": self.holder, "host": self.host, "since": self.since,
                           "beat": self.beat, "ttl": self.ttl, "store": self.store, "id": uuid.uuid4().hex},
                          sort_keys=True)


def _parsed(tag: str, raw: str) -> Hold:
    try:
        value = json.loads(raw.partition("\n\n")[2])
        since, beat, ttl = float(value["since"]), float(value["beat"]), float(value["ttl"])
        return Hold(str(value["kind"]), str(value["holder"]), str(value["host"]), since, beat, ttl,
                    str(value["store"]), tag)
    except (ValueError, KeyError, TypeError) as exc:
        raise ClaimError(f"the hold {tag} names no holder and times: {raw[-120:]!r}") from exc


class Holds:
    """The holds of the repository that ``origin`` of the checkout ``root`` names.

    ``seconds``: how long everything this object asks may take together; without it only :data:`GIT_SECONDS` binds.
    """

    def __init__(self, root: Path, *, seconds: float | None = None, git: Git = _git,
                 clock: Callable[[], float] = time.time) -> None:
        self.root, self._git, self.now, self._seconds = root, git, clock, seconds
        self._end = None if seconds is None else time.monotonic() + seconds
        self._tip = ""

    def _run(self, *argv: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        left = GIT_SECONDS if self._end is None else min(GIT_SECONDS, self._end - time.monotonic())
        if left <= 0:
            raise ClaimError(f"git {argv[0]} was not started: the {self._seconds:.0f} s for the hold were used up")
        return self._git(["-C", str(self.root), *argv], stdin, left)

    def _must(self, what: str, *argv: str, stdin: str = "") -> str:
        proc = self._run(*argv, stdin=stdin)
        if proc.returncode != 0:
            raise ClaimError(f"{what} failed {_said(proc)}")
        return proc.stdout

    @cached_property
    def origin(self) -> str:
        """``host/owner/name`` of the repository, in lower case, as the lease store compares it."""
        return lease_config._canonical_origin_url(lease_config._origin_url(str(self.root)))

    def listing(self) -> dict[str, str]:
        """The object of every hold by the last part of its ref, and the default branch's tip as ``HEAD``, all read now.

        An answer without that tip is no answer: an empty one is never "nobody holds it".
        """
        text = self._must("reading the holds on GitHub", "ls-remote", "origin", "HEAD", f"{FOLDER}/*")
        rows = {name: oid for oid, _, name in (line.partition("\t") for line in text.splitlines())}
        if not rows.get("HEAD"):
            raise ClaimError(f"reading the holds on GitHub named no default branch: {text[:120]!r}")
        self._tip = rows["HEAD"]
        return {name.removeprefix(f"{FOLDER}/"): oid for name, oid in rows.items()
                if name == "HEAD" or (name.startswith(f"{FOLDER}/") and not name.endswith("^{}"))}

    def fetch(self, oids: Iterable[str]) -> None:
        """Have these objects here, by their own ids: a ref that moves meanwhile changes nothing."""
        missing = [oid for oid in oids if self._run("cat-file", "-e", oid).returncode != 0]
        if missing:
            self._must("fetching a hold", *_FETCH, *missing)

    def file(self, commit: str, path: str) -> str | None:
        """The text of ``path`` in ``commit``, or None when it has no such file."""
        self.fetch([commit])
        if not self._must(f"reading the files of {commit}", "ls-tree", commit, "--", path).strip():
            return None
        return self._must(f"reading {path} of {commit}", "show", f"{commit}:{path}")

    def hold(self, tag: str | None) -> Hold | None:
        if tag is None:
            return None
        self.fetch([tag])
        return _parsed(tag, self._must(f"reading the hold {tag}", "cat-file", "tag", tag))

    def read(self, pr: int) -> Hold | None:
        return self.hold(self.listing().get(f"pr-{pr}"))

    def write(self, pr: int, old: Hold | None, new: Hold | None) -> str | None:
        """Replace ``old`` by ``new`` (None: no ref); the ref's new object ("" for none), or None when it had moved."""
        name, before = f"pr-{pr}", old.tag if old is not None else ""
        after = self._tag(pr, new) if new is not None else ""
        proc = self._push(name, before, after)
        if proc.returncode == 0:
            return after
        now = self.listing().get(name, "")  # a refusal and a lost answer look alike: the ref says which it was
        if now == after:
            return after
        if now == before:
            raise ClaimError(f"changing {FOLDER}/{name} failed {_said(proc)}")
        return None

    def _push(self, name: str, before: str, after: str) -> subprocess.CompletedProcess[str]:
        ref = f"{FOLDER}/{name}"
        return self._run("push", "--quiet", "--no-follow-tags", f"--force-with-lease={ref}:{before}", "origin",
                         f"{after}:{ref}")

    def _published(self) -> str:
        """A commit GitHub has, and this checkout too: the default branch's tip."""
        if not self._tip:
            self.listing()
        self.fetch([self._tip])
        return self._tip

    def _tag(self, pr: int, hold: Hold) -> str:
        """A tag object on the default branch's tip, which GitHub has: the push brings no commit with it."""
        tip = self._published()
        text = (f"object {tip}\ntype commit\ntag merge-hold-pr-{pr}\n"
                f"tagger hstack <hstack@localhost> {int(self.now())} +0000\n\n{hold.message()}\n")
        return self._must(f"writing the hold of PR #{pr}", "mktag", stdin=text).strip()

    def mark_shared(self) -> None:
        """Say that a machine shares its leases, once."""
        proc = self._push(SHARED_MARK, "", self._published())
        if proc.returncode != 0 and SHARED_MARK not in self.listing():
            raise ClaimError(f"writing {FOLDER}/{SHARED_MARK} failed {_said(proc)}")
