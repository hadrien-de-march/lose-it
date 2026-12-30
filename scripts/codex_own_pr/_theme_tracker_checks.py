"""The theme lock, the resolution and the checks of the theme tracker append path (moved out of
``deferral_theme_tracker``, unchanged).

``deferral_theme_tracker`` re-exports each: ``LOCK_ROOT``, ``ThemeResolution``, ``theme_lock`` and ``changed_files``
under their names, the checks under their former private names (``_counted``, ``_has_room``, ``_prove_readable``,
``_prove_parent_scope``), which ``_deferral_theme_fold_place`` calls. The move keeps that module under its 400-line
cap while hstack#6659 adds the bounded pick. :func:`rows_have_room` is the ONE room measure of the append, the fold
and the split: the open comment bytes AND the review material of a follow-up naming every open parent, which can be
the larger of the two. :class:`PostRecord` and :func:`read_back` keep a post that GitHub's
reads do not show yet from being repeated (hstack#6826).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from _deferral_theme_cap import rows_state, rows_take_sections
from _deferral_theme_close import SectionState, section_state
from _deferral_theme_sections import BODY_BYTE_LIMIT, Section, ThemeSectionError, counted_sections, same_round
from _own_pr_review_state_manifest import ManifestError, theme_tracker_body
from _theme_inventory_scope import scope_material, theme_scope

from codex_own_pr import deferral_tracker_key as dtk
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError

GhRunner = Callable[[Sequence[str]], str]
LOCK_ROOT = Path.home() / ".hstack" / "deferral-claims"
#: Seconds waited before each read of a section just posted: GitHub can answer a read from before its own write.
READ_BACK_PAUSES = (0.0, 2.0, 5.0)
#: Seconds a post that counted is still remembered: a listing or a timeline asked meanwhile can lack its tracker.
REMEMBERED_SECONDS = 900


@dataclass(frozen=True)
class ThemeResolution:
    """The tracker holding the parent's counted section, and what this call did."""

    number: int
    created: bool
    theme: str
    posted: bool


@contextlib.contextmanager
def theme_lock(repo: str, theme: str, *, root: Path = LOCK_ROOT) -> Iterator[None]:
    """An exclusive local lock on (repo, theme), released on exit even when the body raises."""
    root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(f"{repo.lower()}|{theme}".encode()).hexdigest()[:24]
    with open(root / f"theme-{digest}.lock", "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def changed_files(run_gh: GhRunner, *, repo: str, parent: int) -> list[str]:
    """Every path the parent PR changes; an empty list is refused (no theme can be read from it)."""
    raw = run_gh(["api", f"repos/{repo}/pulls/{parent}/files", "--paginate", "--jq", ".[].filename"])
    paths = [line.strip() for line in raw.splitlines() if line.strip()]
    if not paths:
        raise OrchestrateDeferError(f"PR #{parent} in {repo} lists no changed files; cannot choose its theme")
    return paths


def _scope_over(bodies: Sequence[str], parents: frozenset[int]) -> bool:
    """Whether NO follow-up naming *parents* on the tracker of *bodies* could be reviewed: its material is over the
    limit, or a section it names cannot be read (the tracker read prints which one and why)."""
    try:
        material, _sections = scope_material(theme_tracker_body(bodies, limit=None, lenient=True), parents)
    except ManifestError:
        return True
    return len(material.encode("utf-8")) > BODY_BYTE_LIMIT


def _none_readable(bodies: Sequence[str]) -> bool:
    """Whether the tracker of *bodies* counts sections and not one can be read (:func:`prove_readable` refuses it)."""
    try:
        theme_tracker_body(bodies, limit=None, lenient=True)
    except ManifestError:
        return True
    return False


def name_unreviewable(moves: Sequence[tuple[Section, str]], *, where: str) -> None:
    """Name on stderr each of a split's *moves* that no follow-up could review even alone. Such a section was counted
    before its writer weighed it; the split still moves it, to a tracker of its own, so it blocks no other section."""
    for section, text in moves:
        if _scope_over([text], frozenset({section.parent})):
            print(f"theme split {where}: no follow-up can review the section of #{section.parent} at Source SHA "
                  f"{section.source_sha[:12]}, even alone: its review material is over the {BODY_BYTE_LIMIT}-byte limit "
                  "or cannot be read; it gets a tracker of its own", file=sys.stderr)


def scope_fits(state: SectionState, bodies: Sequence[str], texts: Sequence[str]) -> bool:
    """Whether ONE follow-up naming every open parent of a tracker (*state*, its checked *bodies*) can still be reviewed
    once the section comments *texts* are posted there. The comment bytes do not bound it: the review material carries
    its own keys, so two sections of 15,904 comment bytes made 16,070 bytes of it."""
    parents = frozenset(s.parent for s in (*state.open_sections, *counted_sections(texts)[0]))
    return not _scope_over([*bodies, *texts], parents)


def scope_grouping(state: SectionState, bodies: Sequence[str], texts: Sequence[str]
                   ) -> Callable[[int, Sequence[int], int], bool]:
    """:func:`scope_fits` as ``_deferral_theme_split.chunks`` asks it for a plan of *texts*: group 0 joins the tracker
    of *state* and *bodies*, every later one starts on a new tracker."""
    new = section_state([], tracker=state.tracker)

    def fits(group: int, held: Sequence[int], index: int) -> bool:
        joined = [texts[i] for i in (*held, index)]
        return scope_fits(state, bodies, joined) if group == 0 else scope_fits(new, [], joined)

    return fits


def rows_have_room(comments: object, bodies: Sequence[str], number: int, texts: Sequence[str]) -> bool:
    """Whether tracker *number*, whose comment rows are *comments* and checked bodies *bodies*
    (``deferral_theme_tracker._comment_bodies``, read past a partial's void seal), takes all of *texts* together: under
    the 16 KB cap (``_deferral_theme_cap.rows_take_sections``) and in one follow-up's review (:func:`scope_fits`).

    A tracker with one open section that cannot be read beside readable ones has no room: a follow-up naming them all
    is refused. Two cases keep the tracker, so that the caller refuses by name and never hides them by filing another
    one: a tracker none of whose sections can be read (:func:`prove_readable`), and a parent whose OWN sections there
    could not be reviewed (:func:`prove_parent_scope`; the round is fixed in the parent)."""
    rows = comments if isinstance(comments, list) else []
    try:
        if not rows_take_sections(rows, bodies, tracker=number, texts=texts):
            return False
        if _none_readable(bodies):
            return True
        added = {section.parent for section in counted_sections(texts)[0]}
        return (any(_scope_over([*bodies, *texts], frozenset({parent})) for parent in added)
                or scope_fits(rows_state(rows, bodies, tracker=number), bodies, texts))
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(str(exc)) from exc


def has_room(row: Mapping[str, object], bodies: Sequence[str], number: int, section: str) -> bool:
    """Whether tracker *number* (its *row*) takes the one *section* (:func:`rows_have_room`)."""
    return rows_have_room(row.get("comments"), bodies, number, [section])


def has_room_to_split(row: Mapping[str, object], bodies: Sequence[str], number: int, section: str) -> bool:
    """:func:`has_room` for a split, which moves sections already accepted: two rounds of one parent that no review
    could hold together are moved apart, never refused."""
    comments = row.get("comments")
    state = rows_state(comments if isinstance(comments, list) else [], bodies, tracker=number)
    return has_room(row, bodies, number, section) and scope_fits(state, bodies, [section])


def prove_readable(bodies: Sequence[str], *, where: str, limit: int | None = None) -> None:
    """Refuse, naming *where*, *bodies* a follow-up could not read as one manifest (QTP #23009): with *limit*
    ONE section alone, strictly; a whole tracker (hstack#5669) leniently, as follow-ups read it (QTP #24125)."""
    try:
        theme_tracker_body(bodies, limit=limit, lenient=limit is None)
    except ManifestError as exc:
        raise OrchestrateDeferError(f"{where} would not read as one originals manifest: {exc}") from exc


def prove_parent_scope(bodies: Sequence[str], *, parent: int, where: str) -> None:
    """Refuse a post after which parent #``parent``'s sections, the smallest scope a follow-up's ``Sections:`` line
    can name, would exceed the review limit (``theme_scope``): an earlier round of the same parent plus this one
    could otherwise never be reviewed (hstack#5679)."""
    try:
        theme_scope(theme_tracker_body(bodies, limit=None, lenient=True), frozenset({parent}))
    except ManifestError as exc:
        raise OrchestrateDeferError(f"cannot defer parent #{parent} to theme tracker {where}: its sections there "
                                    f"could not be read by one follow-up review; fix this round in the parent ({exc})"
                                    ) from exc


def findings_of(section_text: str) -> str:
    """A section's findings: what follows its ``owner:`` / ``**Source SHA:**`` block (``render_section``'s shape)."""
    return section_text.split("\n\n", 2)[-1].strip()


def counted_round(bodies: Sequence[str], *, parent: int, source_sha: str, tracker: int, expected: str) -> bool:
    """True when *bodies* count this parent's section at *source_sha* recording *expected*'s findings.

    A counted section with OTHER findings (a re-review of the same head that changed them, or another host's post of
    the same round) is refused naming the tracker, the parent and the SHA, never taken as this round's record (QTP
    #23009, #23018). EVERY section of the round is compared, whatever their order: the manifest counts them all.
    """
    try:
        existing = same_round(counted_sections(bodies)[0], parent=parent, source_sha=source_sha)
    except ThemeSectionError:
        return False
    if not existing:
        return False
    if any(findings_of(section.body) != findings_of(expected) for section in existing):
        raise OrchestrateDeferError(
            f"theme tracker #{tracker} already records DIFFERENT findings for parent #{parent} at Source SHA "
            f"{source_sha[:12]} (a re-review of the same head changed them); a section is never rewritten, so "
            "the new findings need a new head or the operator"
        )
    return True


def shown(bodies: Sequence[str], section: str) -> bool:
    """Whether the comment stream *bodies* shows the posted *section* at all, counted or not (after a seal)."""
    return section.strip() in {body.strip() for body in bodies}


@dataclass(frozen=True)
class PostRecord:
    """Which tracker received this round's section: on disk from its post until a read settles where it counts, and
    :data:`REMEMBERED_SECONDS` more where it counts. The run that posted sees the section on its tracker, but GitHub
    can still answer the next run with neither the tracker nor the section, and that run filed a second tracker for
    the same round seven seconds later (QTP #29790 and #29791, 2026-12-28).

    The file lies beside the theme lock and is written and read under it, so every writer of this host and user (the
    janitor's deferral, the daemon, a run by hand) sees it: a re-run reads that tracker before it posts anything. A
    run on another host, or in a runner's own home, does not see it: there only :func:`read_back`'s repeated reads
    stand between a late read and a second post."""

    path: Path
    repo: str
    theme: str
    parent: int
    sha: str

    @classmethod
    def of(cls, root: Path, *, repo: str, theme: str, parent: int, sha: str) -> PostRecord:
        key = hashlib.sha256(f"{repo.lower()}|{theme}|{parent}|{sha.lower()}".encode()).hexdigest()[:24]
        return cls(root / f"posted-{key}.json", repo, theme, parent, sha)

    def _read(self) -> tuple[int, float | None] | None:
        """The recorded tracker and when its section was first seen to count (``None``: not yet), or ``None`` without
        a record; an unreadable one refuses."""
        try:
            return _tracker_and_time(json.loads(self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise OrchestrateDeferError(
                f"the record of a posted section, {self.path}, cannot be read ({exc!r}); nothing is posted: it names "
                f"the tracker that may already hold parent #{self.parent} at Source SHA {self.sha[:12]}") from exc

    def pending(self) -> int | None:
        """The tracker to read before any post: an earlier post still waits on it, or counted there a short time ago.
        ``None`` without one."""
        found = self._read()
        return None if found is None or _is_past(found[1]) else found[0]

    def write(self, number: int, *, counted: bool = False) -> None:
        """Right after the post: tracker *number* received the section; *counted*, a read showed that it counts there.
        The first such read sets the time, and no later one restarts it. Replaced whole, never half written."""
        row: dict[str, object] = {"tracker": number, "repo": self.repo, "theme": self.theme, "parent": self.parent,
                                  "source_sha": self.sha}
        if counted:
            found = self._read()
            first = found[1] if found is not None and found[0] == number else None
            row["counted_at"] = time.time() if first is None else first
        draft = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            draft.write_text(json.dumps(row) + "\n", encoding="utf-8")
            os.replace(draft, self.path)
        except OSError as exc:
            raise OrchestrateDeferError(
                f"theme tracker {self.repo}#{number} accepted the section for parent #{self.parent} (Source SHA "
                f"{self.sha[:12]}), but {self.path} cannot be written: {exc}. Re-run only once #{number} shows the "
                "section, or it is posted twice") from exc

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)

    def settle(self, number: int, read: Callable[[], bool | None]) -> bool:
        """:func:`read_back`'s verdict on tracker *number*: the record of a section that counts there is kept for its
        time, that of one excluded there ends. A refusal keeps it as it is, and so does a read that failed."""
        landed = read_back(where=f"{self.repo}#{number}", parent=self.parent, sha=self.sha, read=read,
                           record=self.path)
        if landed:
            self.write(number, counted=True)
        else:
            self.clear()
        self.drop_past()
        return landed

    def drop_past(self) -> None:
        """Remove the records of this repository and theme that are past their time. Another theme's lock is not held
        here, so its records stay. One that cannot be read stays too, and one that cannot be removed: stderr names both,
        and the section landed all the same."""
        for path in self.path.parent.glob("posted-*.json"):
            try:
                row = json.loads(path.read_text(encoding="utf-8"))
                same = (str(row["repo"]).lower(), row["theme"]) == (self.repo.lower(), self.theme)
                past = same and _is_past(_tracker_and_time(row)[1])
            except FileNotFoundError:
                continue  # its own round has just ended it
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(f"theme tracker {self.repo}: the record {path} cannot be read, it stays: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            try:
                if past:
                    path.unlink()
            except OSError as exc:
                print(f"theme tracker {self.repo}: the old record {path} cannot be removed: {exc}", file=sys.stderr)


def _tracker_and_time(row: Mapping[str, object]) -> tuple[int, float | None]:
    """The tracker a record's *row* names and when its section was first seen to count; any other shape raises."""
    number, counted = row["tracker"], row.get("counted_at")
    if type(number) is not int:
        raise TypeError(f"tracker is {number!r}, not a number")
    if counted is not None and (isinstance(counted, bool) or not isinstance(counted, (int, float))):
        raise TypeError(f"counted_at is {counted!r}, not a time")
    return number, counted


def _is_past(counted: float | None) -> bool:
    """Whether a section first seen to count at *counted* did so longer ago than it is remembered."""
    return counted is not None and time.time() - counted > REMEMBERED_SECONDS


def read_back(*, where: str, parent: int, sha: str, read: Callable[[], bool | None], record: Path) -> bool:
    """*read*'s verdict on a section posted on *where*: ``True`` counted there, ``False`` excluded there (post it on
    another tracker). ``None``, the read does not show the post, is no evidence that the post is missing: it is read
    again after each of :data:`READ_BACK_PAUSES`, then refused. A second post would record the round twice."""
    for pause in READ_BACK_PAUSES:
        time.sleep(pause)
        landed = read()
        if landed is not None:
            return landed
    raise OrchestrateDeferError(
        f"theme tracker {where} accepted the section for parent #{parent} (Source SHA {sha[:12]}), but "
        f"{len(READ_BACK_PAUSES)} reads of its comments do not show it; nothing is posted again. Cross-link nothing "
        f"and re-run on this host: {record} makes the re-run read that tracker before any post. Remove that file only "
        "if the comment itself was deleted"
    )


def take(run_gh: GhRunner, *, repo: str, number: int, row: Mapping[str, object], bodies: Sequence[str], parent: int,
         added: str | None) -> tuple[int, bool]:
    """Tracker *number* as this round's destination, once readable, its parent scope reviewable with *added* (the
    section to post; ``None`` when it holds the round already, proven too: a retry of a refused deferral must refuse
    again while the scope is oversized) and labelled."""
    prove_readable(bodies, where=f"theme tracker {repo}#{number}")
    prove_parent_scope(bodies if added is None else [*bodies, added], parent=parent, where=f"{repo}#{number}")
    dtk._ensure_reused_tracker_labelled(run_gh, repo=repo, row=dict(row))
    return number, added is None


def reuse_counted_round(
    run_gh: GhRunner, *, repo: str, number: int, row: Mapping[str, object], bodies: Sequence[str], parent: int,
    source_sha: str, section: str,
) -> bool:
    """True when tracker *number* already counts this round with *section*'s findings; it is then proven readable
    (never cross-link an unreadable tracker) and labelled (the gate refuses an unlabelled one) for reuse (#5519)."""
    if not counted_round(bodies, parent=parent, source_sha=source_sha, tracker=number, expected=section):
        return False
    prove_readable(bodies, where=f"theme tracker {repo}#{number}")
    prove_parent_scope(bodies, parent=parent, where=f"{repo}#{number}")
    dtk._ensure_reused_tracker_labelled(run_gh, repo=repo, row=dict(row))
    return True


def is_sealed(row: Mapping[str, object], bodies: Sequence[str]) -> bool:
    """Sealed: closed, a ``**Sealed by:**`` comment that is not void (the bodies come from
    ``deferral_theme_tracker._comment_bodies``, which blanks a partial's void seal), or any PR GitHub links as
    closing it."""
    _sections, sealed_by = counted_sections(bodies)
    return row.get("state") != "OPEN" or sealed_by is not None or bool(row.get("closedByPullRequestsReferences"))


def argument_parser() -> argparse.ArgumentParser:
    """The command line of ``deferral_theme_tracker``."""
    parser = argparse.ArgumentParser(description="Append the deferred MEDIUMs of a parent to its THEME tracker.")
    parser.add_argument("--repo", required=True, help="owner/repo")
    parser.add_argument("--parent", required=True, type=int, help="the MEDIUM-deferred parent PR number")
    parser.add_argument("--base-ref", required=True, help="the parent's baseRefName, whose .hstack.yaml is read")
    parser.add_argument("--owner", required=True, help="who owns the follow-up (the section's owner: line)")
    parser.add_argument("--source-sha", required=True, help="the parent head the findings were captured on")
    parser.add_argument("--verdict-file", required=True, help="the parent's current-head Agent Review comment body")
    return parser
