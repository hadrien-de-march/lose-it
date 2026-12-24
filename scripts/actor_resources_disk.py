"""The DISK columns of ``actor_resources.py``: worktrees plus the repo's caches, in APFS private bytes.

Both readers are the ones programme row 1 ships (``worktree_events.py``): its ``measure`` gives a tree's private
bytes (clone-aware, never ``du``, which counts a clone's shared blocks again), and ``worktree_events_net`` gives
the net GiB/h per repo x runtime from the claim, release and reap log. While that module is not in this checkout
every disk cell reads UNMEASURED naming it, never a ``du`` figure; one that is here but fails to load, and an event
log with an unreadable line, stop the measure naming the cause (hstack#5602).

The trees of an actor:

* repo x runtime: each ``<pool>/<repo directory>/<slot>`` of that runtime's pools, and for Claude each
  ``<checkout>/.claude/worktrees/<slot>`` (the built-in worktrees);
* repo x none: each of the repo's ``cache_roots``;
* other x runtime: a pool directory that matches no repo, measured as one tree.

An actor's figure counts its trees on every volume; the part on another volume than the home directory's, whose free
space the host totals read, is kept beside it (``away``), so the totals never add it to that free space.

Measuring runs under ONE deadline (``--disk-seconds``). With the layout's ``disk_cache``, a tree whose cached size
is still valid is not walked, and the others are walked never-measured, then oldest, first
(``actor_resources_disk_cache.py``). A tree with no size younger than the cache's max age at the deadline stays
unmeasured and the actor's figure is PARTIAL, printed with the trees measured out of the trees found, never as the
whole.
"""
from __future__ import annotations

import argparse
import datetime
import functools
import importlib
import sys
import threading
import time
from collections.abc import Callable, Collection, Sequence
from pathlib import Path
from types import ModuleType
from typing import Literal, NamedTuple

from actor_resources_config import Layout, Repo, normal, repo_named
from actor_resources_disk_cache import CACHED, TreeCache, off_volume
from actor_resources_disk_cache import DiskUsage as DiskUsage  # re-exported: callers read it here
from actor_resources_procs import NO_RUNTIME, OTHER, TOTAL_SECONDS_FLAG, Total, now

GIB = 1024 ** 3
#: How the row 1 tree reader answers a tree that passed the bound it was given.
_TIMEOUT = "null:timeout after "
Measure = Callable[[str, float], str]
MISSING_READER = ("UNMEASURED: worktree_events.py (programme actor-budgets-2026-12 row 1, the APFS private-bytes "
                  "reader and the net reader) is not in this checkout")
MISSING_NET = "worktree_events_net.py (the net GiB/h reader of programme actor-budgets-2026-12 row 1) is missing"
_WORKERS = 4
TREE_TIMEOUT_SECONDS = 20.0
DISK_SECONDS_FLAG = "--disk-seconds"
#: How long past its deadline a tree reader may take to answer (kill and reap of its child) before the measure
#: stops waiting for it: a reader stuck in an uninterruptible read on a full disk never answers, and one such
#: tree used to hold the whole measure until the recorder's outer bound discarded it, recording nothing.
READER_GRACE_SECONDS = 15.0


def repo_for_directory(name: str, repos: Sequence[Repo]) -> str | None:
    """The repo a pool directory belongs to: its name is an alias, or ``<alias>-<suffix>``; the longest alias wins."""
    wanted = normal(name)
    best: tuple[int, str] | None = None
    for repo in repos:
        for alias in repo.aliases:
            if (wanted == alias or wanted.startswith(alias + "-")) and (best is None or len(alias) > best[0]):
                best = (len(alias), repo.name)
    return best[1] if best else None


def _subdirectories(path: Path) -> list[Path]:
    """The directories directly under ``path`` (no symlink followed); a missing one has none. One that exists and
    cannot be listed raises, naming it."""
    try:
        return sorted(child for child in path.iterdir() if child.is_dir() and not child.is_symlink())
    except (FileNotFoundError, NotADirectoryError):
        return []


def pool_directories(layout: Layout) -> list[tuple[Path, str, str | None]]:
    """(directory, runtime, repo or None) for every directory directly under a pool root."""
    return [(directory, runtime, repo_for_directory(directory.name, layout.repos))
            for runtime, pools in layout.pools.items() for pool in pools for directory in _subdirectories(pool)]


def discover_trees(layout: Layout, other: str, no_runtime: str) -> list[tuple[tuple[str, str], str]]:
    """((repo, runtime), tree path) for every worktree and cache root of the layout, sorted."""
    trees: list[tuple[tuple[str, str], str]] = []
    for directory, runtime, repo in pool_directories(layout):
        if repo is None:
            trees.append(((other, runtime), str(directory)))
        else:
            trees += [((repo, runtime), str(slot)) for slot in _subdirectories(directory)]
    for repo_entry in layout.repos:
        if repo_entry.checkout is not None:
            builtin = repo_entry.checkout / ".claude" / "worktrees"
            trees += [((repo_entry.name, "claude"), str(slot)) for slot in _subdirectories(builtin)]
        trees += [((repo_entry.name, no_runtime), str(root))
                  for root in layout.cache_roots.get(repo_entry.name, ()) if root.is_dir()]
    return sorted(set(trees))


def optional_module(name: str) -> ModuleType | None:
    """Row 1's module ``name``, or None when that module itself is not in this checkout.

    Only its OWN absence is optional: a module that is here and fails to load (a dependency it imports is missing,
    a syntax error) is a broken install and raises, naming the module and the cause."""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name == name:
            return None
        raise RuntimeError(f"{name}.py is in this checkout but could not load: {exc!r}") from exc
    except Exception as exc:
        raise RuntimeError(f"{name}.py is in this checkout but could not load: {exc!r}") from exc


def load_measure() -> Measure | None:
    """Row 1's bounded private-bytes reader, or None while ``worktree_events.py`` is not beside this file."""
    module = optional_module("worktree_events")
    if module is None:
        return None
    reader: Measure = module.measure
    return reader


def _interleave(trees: Sequence[tuple[tuple[str, str], str]]) -> list[tuple[tuple[str, str], str]]:
    """Round-robin over the actors, so a short deadline measures some trees of each instead of all of the first."""
    by_actor: dict[tuple[str, str], list[str]] = {}
    for actor, path in trees:
        by_actor.setdefault(actor, []).append(path)
    ordered: list[tuple[tuple[str, str], str]] = []
    depth = 0
    while len(ordered) < len(trees):
        ordered += [(actor, paths[depth]) for actor, paths in by_actor.items() if depth < len(paths)]
        depth += 1
    return ordered


def measure_trees(trees: Sequence[tuple[tuple[str, str], str]], measure: Measure | None, seconds: float,
                  clock: Callable[[], float] = time.monotonic, workers: int = _WORKERS,
                  tree_seconds: float = TREE_TIMEOUT_SECONDS, flag: str = DISK_SECONDS_FLAG,
                  deadline_hit: threading.Event | None = None,
                  total_end: float | None = None,
                  cache: TreeCache | None = None, grace: float = READER_GRACE_SECONDS,
                  elsewhere: Collection[str] = ()) -> dict[tuple[str, str], DiskUsage]:
    """Private bytes per actor; without a reader, or past the deadline, a tree stays unmeasured with its reason.
    One tree gets at most ``tree_seconds`` (``--tree-seconds``) of the time left. ``flag`` names the option that
    set ``seconds``: ``--total-seconds`` when the measure's total deadline left less than ``--disk-seconds``.
    ``deadline_hit`` is set when the deadline itself stopped a tree: one not reached, or one that timed out on
    the time left rather than on its own ``tree_seconds`` (never for a tree that failed for another reason).
    ``total_end`` is the measure's total's absolute end on ``clock``: no tree is read at or past it. ``cache``
    walks only the trees without a valid cached size, oldest first, and answers for the rest; it is saved after.
    A tree it only refreshes (``TreeCache.to_refresh``) starts a walk only while a whole ``tree_seconds`` is left,
    and never marks the deadline hit: its valid size stands when it is not walked. The trees at the ``elsewhere``
    paths (``off_volume``) are tallied in ``away`` too."""
    real_start, started = time.monotonic(), clock()  # fixed first: counting the trees is charged to it (hstack#5768)
    deadline = started + seconds if total_end is None else min(started + seconds, total_end)
    # Real time, absolute: cache planning below is charged to it, never given a fresh budget (hstack#6147).
    hard_end = real_start + max(deadline - started, 0.0) + grace
    usage: dict[tuple[str, str], DiskUsage] = {}
    for actor, _path in trees:
        usage.setdefault(actor, DiskUsage()).trees += 1
    if measure is None or not trees:
        return _without_reader(usage, trees, elsewhere)
    reader = measure
    not_reached = f"null:not reached before the {flag} deadline"

    def one(path: str) -> str:
        left = deadline - clock()
        result = reader(path, min(tree_seconds, left)) if left > 0 else not_reached
        if deadline_hit is not None and (left <= 0 or (left < tree_seconds and result.startswith(_TIMEOUT))):
            deadline_hit.set()
        return result

    def spare(path: str) -> str | None:
        return reader(path, tree_seconds) if deadline - clock() >= tree_seconds else None

    ordered = _interleave(trees)
    bound = (hard_end, functools.partial(_stuck, deadline_hit, grace, flag), not_reached)
    _tally(usage, ordered, _answers([path for _actor, path in ordered], (one, spare), workers, cache, bound), elsewhere)
    return usage


def _without_reader(usage: dict[tuple[str, str], DiskUsage], trees: Sequence[tuple[tuple[str, str], str]],
                    elsewhere: Collection[str]) -> dict[tuple[str, str], DiskUsage]:
    """``usage`` with every tree unmeasured for want of a reader, and still told apart by volume."""
    _tally(usage, trees, [f"null:{MISSING_READER}"] * len(trees), elsewhere)
    return usage


def _stuck(deadline_hit: threading.Event | None, grace: float, flag: str) -> str:
    """The reason of a tree whose reader never returned; it also marks the deadline as hit."""
    if deadline_hit is not None:
        deadline_hit.set()
    return f"null:the tree reader did not return within {grace:g} s of the {flag} deadline"


def _run_bounded(jobs: Sequence[tuple[Callable[[str], str | None], str]], workers: int,
                 hard_end: float) -> list[tuple[str | None] | Literal["running"] | None]:
    """Each job's answer, wrapped; ``"running"`` for a job started and not answered, None for one never started,
    at the absolute real-monotonic ``hard_end`` (the measure's clock may be a fake one, so it is never read here).
    The workers are
    daemon threads the command abandons: a reader stuck past its own bound cannot hold the measure (a thread pool
    would wait for it on exit)."""
    results: list[tuple[str | None] | Literal["running"] | None] = [None] * len(jobs)
    errors: list[BaseException] = []
    lock = threading.Lock()
    queue = iter(range(len(jobs)))

    def work() -> None:
        while time.monotonic() < hard_end:
            with lock:
                index = next(queue, None)
            if index is None:
                return
            walker, path = jobs[index]
            results[index] = "running"
            try:
                results[index] = (walker(path),)
            except BaseException as exc:  # noqa: BLE001  re-raised by the caller below
                errors.append(exc)
                return

    threads = [threading.Thread(target=work, daemon=True) for _ in range(min(workers, len(jobs)))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(hard_end - time.monotonic(), 0.0))
    if errors:
        raise errors[0]
    return results.copy()  # a thread the command abandons may still write its slot


def _answers(paths: Sequence[str], walkers: tuple[Callable[[str], str], Callable[[str], str | None]], workers: int,
             cache: TreeCache | None, bound: tuple[float, Callable[[], str], str]) -> list[str]:
    """Each tree's answer, in ``paths`` order: all walked without a cache; with one, only the trees it cannot
    answer for, stalest first, then in the time left the valid sizes due for a refresh, and the cache (saved
    after) answers for the rest. ``walkers`` is (the walk of a needed tree, the walk of a refresh in spare time);
    ``bound`` is (the absolute real-monotonic cutoff, the reason text of a walk that started and never returned, the
    reason text of a needed tree whose walk never started)."""
    one, spare = walkers
    walk = list(paths) if cache is None else cache.to_walk(paths)
    refresh = [] if cache is None else cache.to_refresh(paths)
    jobs: list[tuple[Callable[[str], str | None], str]] = [(one, path) for path in walk]
    jobs += [(spare, path) for path in refresh]
    hard_end, stuck, not_reached = bound
    outcomes = _run_bounded(jobs, workers, hard_end)
    walked: dict[str, str] = {}
    abandoned: dict[str, str] = {}
    for (walker, path), outcome in zip(jobs, outcomes, strict=True):
        if isinstance(outcome, str):  # a reader started and never returned, a refresh of a cached size included
            abandoned[path] = walked[path] = stuck()
            print(f"actor_resources: disk tree {path!r}: {walked[path].removeprefix('null:')}", file=sys.stderr)
        elif outcome is None and walker is one:
            stuck()  # the deadline stopped the measure, though no reader started for this tree
            walked[path] = not_reached
            print(f"actor_resources: disk tree {path!r}: {not_reached.removeprefix('null:')}", file=sys.stderr)
        elif outcome is not None and outcome[0] is not None:
            walked[path] = outcome[0]
    if cache is None:
        return [walked[path] for path in paths]
    answers = [abandoned[path] if path in abandoned else cache.answer(path, walked.get(path)) for path in paths]
    cache.save()
    return answers


def _tally(usage: dict[tuple[str, str], DiskUsage], ordered: Sequence[tuple[tuple[str, str], str]],
           results: Sequence[str], elsewhere: Collection[str] = ()) -> None:
    """Add each tree's answer to its actor's row, and to the row's ``away`` part for a tree on another volume."""
    for (actor, path), result in zip(ordered, results, strict=True):
        row = usage[actor]
        _count(row, path, result)
        if path in elsewhere:
            row.away = row.away or DiskUsage()
            row.away.trees += 1
            _count(row.away, path, result)


def _count(row: DiskUsage, path: str, result: str) -> None:
    """One tree's answer in ``row``: bytes measured, a tree gone, or the reason it is unmeasured."""
    if result.startswith(CACHED):
        result, age = result.removeprefix(CACHED).split(":")
        row.cached += 1
        row.oldest_cached_seconds = max(row.oldest_cached_seconds, float(age))
    if result.isdigit():
        row.measured += 1
        row.private_bytes += int(result)
    elif result == "absent":
        row.trees -= 1  # removed between the listing and the measurement: not a tree any more
    elif len(row.reasons) < 3:
        row.reasons.append(f"{path}: {result.removeprefix('null:')}")


class NetRate(NamedTuple):
    """One actor's net GiB/h (None: no tree size is known), its worktrees held (None: no event), and why the rate is
    an estimate (``worktree_events_net``'s ``estimate``), ``""`` for one resting on measured trees."""

    gib_per_h: float | None
    held: int | None
    estimate: str = ""


NetRates = dict[tuple[str, str], NetRate]


def by_layout_name(events: list[dict[str, object]], layout: Layout) -> list[dict[str, object]]:
    """``events`` with each repo renamed to the layout's name (a claim logs its checkout's slug, an older one its
    GitHub name), BEFORE they are grouped: one repo's events form one group, so its tree size and its rounding are
    the same whatever names they were logged under. An unknown name keeps its own row; an alias two repos share
    raises ConfigError naming both, since nobody can tell whose usage it was (``repo_named``)."""
    return [dict(event, repo=repo_named(layout, str(event.get("repo") or "unknown")) or event.get("repo"))
            for event in events]


def net_rates(window: str, layout: Layout | None = None) -> tuple[NetRates | None, str]:
    """((repo, runtime) -> its ``NetRate``, note) from row 1's event log over ``window``, keyed by the
    layout's repo names (the event log's own names without a layout).

    Only an intact log is read: one unreadable line may be a lost claim or release, which changes both the sign of
    a rate and the held count, so the reading stops naming the log rather than publish the readable subset. An
    actor with no event in the log has no entry here; the table reads its rate as a measured 0: the intact log is
    the measure, and silence in it means no claim. A log that does not EXIST is no measure at all (lost, or never
    written on this host): the rates are None and every net cell reads UNMEASURED naming it (hstack#5655), while
    the other readings of the measure stand."""
    events = optional_module("worktree_events")
    if events is None:
        return {}, MISSING_READER
    net = optional_module("worktree_events_net")
    if net is None:
        raise RuntimeError(f"{MISSING_NET}: worktree_events.py is here, so row 1 is installed only in part")
    hours = net.window_hours(window)  # refused naming the value whether or not the log exists
    log = events.log_path()
    text = net.read_log_text(log)  # the one reader: non-blocking, a regular file, strict UTF-8 (hstack#5713)
    if text is None:
        return None, (f"UNMEASURED net disk: the worktree event log {log} does not exist (lost, or no claim was ever "
                      "logged on this host), so no net GiB/h is known; a worktree claim writes it")
    rows, unreadable = net.parse_log_text(text)  # newline-split only, like every reader (hstack#5718)
    net.require_intact(rows, unreadable, log, window)  # a lost or unplaceable event would change a rate: refused
    named = rows if layout is None else by_layout_name(rows, layout)
    table = net.net_rows(named, hours, datetime.datetime.now(datetime.UTC))
    rates = {(str(row["repo"]), str(row["runtime"])): NetRate(row["net_gib_per_h"], int(row["held"]), row["estimate"])
             for row in table}
    return rates, f"net disk: {len(rows)} event(s) of {log} over {window}"


#: The phases the measure's total deadline cuts when the net disk reading or the trees do not finish inside it.
NET_PHASE = "the net disk reading"
TREE_PHASE = "the tree measuring"


def unlisted(layout: Layout) -> dict[tuple[str, str], DiskUsage]:
    """An UNMEASURED disk reading, naming the total, for every (repo or ``other``, runtime) a tree could belong
    to, when the total ran out before the trees were listed: never the measured 0 an empty listing would read."""
    cause = f"the trees were not listed within the {TOTAL_SECONDS_FLAG} deadline of the whole measure"
    owners = [repo.name for repo in layout.repos] + [OTHER]
    return {(owner, runtime): DiskUsage(reasons=[cause], unlisted=cause)
            for owner in owners for runtime in (*layout.runtime_names, NO_RUNTIME)}


def net_rates_within(window: str, layout: Layout, total: Total) -> tuple[NetRates | None, str]:
    """``net_rates`` within what is left of the measure's ``total``: past it, None (every net cell UNMEASURED
    naming the total, never a measured 0) and the phase cut; an error of the reader goes up (hstack#5760)."""
    read = total.within(NET_PHASE, lambda: net_rates(window, layout))
    return read if read is not None else (None, f"UNMEASURED net disk: not read within the {TOTAL_SECONDS_FLAG} "
                                                "deadline of the whole measure")


def read_disk(args: argparse.Namespace, layout: Layout, total: Total) -> tuple[dict[tuple[str, str], DiskUsage], bool]:
    """The trees measured within ``--disk-seconds`` or what is left of the measure's ``total``; the phase is cut
    only when the total set the deadline and that deadline stopped a tree (``deadline_hit``, hstack#5760). When the
    total ends while the trees are told apart by volume, no size is claimed, a cached one included: each tree reads
    not reached, never bytes of an unknown volume."""
    measure = load_measure()
    trees = total.within(TREE_PHASE, lambda: discover_trees(layout, OTHER, NO_RUNTIME))
    if trees is None:
        return unlisted(layout), measure is not None
    elsewhere = total.within(TREE_PHASE, lambda: off_volume([path for _actor, path in trees], Path.home()))
    end, flag = total.phase_end(args.disk_seconds, DISK_SECONDS_FLAG)  # the end and its flag from one reading
    hit = threading.Event()
    cached = layout.disk_cache if measure is not None and elsewhere is not None else None
    cache = TreeCache(cached) if cached is not None else None
    found = measure_trees(trees, measure, end - now(), clock=now, tree_seconds=args.tree_seconds, flag=flag,
                          deadline_hit=hit, total_end=end, cache=cache, elsewhere=elsewhere or ())
    if flag == TOTAL_SECONDS_FLAG and hit.is_set():
        total.record_cut(TREE_PHASE)
    return found, measure is not None
