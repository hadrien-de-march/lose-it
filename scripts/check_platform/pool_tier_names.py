"""The serve tier of each job name, remembered longer than the week the tier rows grade (``pool_tier_wait``).

The scaler's ledger records a job only when it minted a runner for it, so a job a waiting runner takes at once leaves
no record. The better a tier is served, the fewer of its names the ledger still holds, and a name it no longer holds has
no tier: its jobs would leave the row just when they stop waiting. Measured on 2026-12-31: the last record of hstack's
``quality`` job was 1.6 days old, while each of its 22 newest runs had started within 5 s. A week after that record the
row would have graded the tier without it.

So the last tier each ``(repository, job name)`` was recorded with is kept in a file beside the board's cache:

* the newest record wins, whether the ledger or the file holds it;
* a name is forgotten :data:`KEPT_DAYS` after its last record, however long no board ran in between;
* a kept name never adds a repository. Only those the ledger names within the window are listed on GitHub, so a retired
  repository is not asked for;
* an offline replay reads the file and never writes it.

No setting of the board changes what the scaler recorded, so the file outlives a changed setting, which the board's own
cache does not. Should the board be pointed at another ledger, the names of the former one go a week later.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from check_platform.context import Context, GhReader, parse_instant, state_dir
from check_platform.pool_tier_github import TierOf
from check_platform.rows import MeasureError

KEPT_NAME: Final = "pool-tier-names.json"
SCOPE: Final = "pool tier names"
#: UNVALIDATED: judged. Long enough for a job that needs no new runner for weeks, short enough that a job moved to
#: another tier, and never recorded there, is not graded under its old one for good.
KEPT_DAYS: Final = 30
#: All names are ONE answer of the file. UNVALIDATED: judged; hstack's 2,375 names of eight days took 0.24 MB.
KEPT_MAX_BYTES: Final = 10_000_000

#: ``(repository lowercased, job name)`` -> when it was last served, and its tier then.
LastTiers = dict[tuple[str, str], tuple[datetime, str]]


def _refused(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    raise MeasureError(f"gh {' '.join(argv)[:160]}", f"{KEPT_NAME} only keeps names: it makes no GitHub call")


def _store(ctx: Context) -> GhReader:
    """The file of kept names: the board's cache mechanics (atomic write, merge), with no GitHub call."""
    store = GhReader(state_dir(ctx.board, ctx.home) / KEPT_NAME, ctx.now, offline=ctx.offline, runner=_refused,
                     answer_max_bytes=KEPT_MAX_BYTES)
    store.scope = SCOPE
    return store


def _entry(saved: object) -> tuple[tuple[str, str], tuple[datetime, str]]:
    match saved:
        case [str(repo), str(name), str(at), str(tier)]:
            return (repo, name), (parse_instant(at), tier)
    raise ValueError(f"got the entry {str(saved)[:200]}")


def _kept(store: GhReader, ledger: Path) -> LastTiers:
    """The names an earlier run kept. One answer holds them all, so it is read for as long as its newest name may last;
    :func:`known_tiers` drops each name by the date of its own record."""
    saved = store.peek(str(ledger), timedelta(days=KEPT_DAYS).total_seconds())
    if saved is None:
        return {}
    try:
        if not isinstance(saved, list):
            raise ValueError(f"got {type(saved).__name__}")
        return dict(_entry(one) for one in saved)
    except ValueError as exc:
        raise MeasureError(f"read {KEPT_NAME}", f"expected [repository, job, instant, tier] entries: {exc}; delete it "
                           "from the board's state_dir") from exc


def known_tiers(ctx: Context, ledger: Path, recorded: LastTiers, since: datetime) -> TierOf:
    """The tier of every name ``recorded`` in the ledger or kept from an earlier board run, for the repositories the
    ledger names since ``since``; a live run keeps what it learnt."""
    store = _store(ctx)
    names = _kept(store, ledger)
    for key, record in recorded.items():
        if key not in names or record[0] >= names[key][0]:
            names[key] = record
    names = {key: record for key, record in names.items() if record[0] >= ctx.now - timedelta(days=KEPT_DAYS)}
    if not ctx.offline:
        entries = [[repo, name, at.isoformat(), tier] for (repo, name), (at, tier) in sorted(names.items())]
        store.remember(str(ledger), -1.0, lambda: entries)
        store.flush()
    listed = {repo for (repo, _name), (at, _tier) in recorded.items() if at >= since}
    return {key: tier for key, (_at, tier) in names.items() if key[0] in listed}
