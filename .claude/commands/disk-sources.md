---
description: "Disk sources: a measured, read-only census of every source that fills a host's disk, reconciled to the volume, and the standard optimizations ranked by GiB per AI %. Measures and ranks only, never deletes."
argument-hint: "[census [--host H] [--budget-seconds S]] [optimize [--horizon H]]"
---

# Disk sources — who fills the disk, how fast, and what frees the most per AI %

**Use it for:** "disk sources", "who fills the disk", "disk census", "which disk optimization first". It is the measuring
step of `/clean-disk`, which starts from it when this script is present. **Not for:** reclaiming space (`/clean-disk`
does that, tier by tier), or sizing one folder (`python3 scripts/disk_private_size.py <folder>`).

**It never deletes, moves, compresses or prunes anything.** It measures and ranks; the executors it names apply,
through their own gates.

## Commands

One script, `python3 scripts/disk_sources.py <command>` (standard library, read-only; the census lowers its own CPU
and disk I/O priority first).

| Command | What it measures | Tag | Wall |
|---|---|---|---|
| `census` | every source of each catalogue host in PRIVATE bytes (what removing it frees), its class, owner and measured rate; the sources partition the volume, so `used - sum` is the named residual | [M] | bounded by `--budget-seconds` (default 600) |
| `optimize` | each catalogue optimization sized on the newest census and ranked by GiB freed over `--horizon` hours per AI % | [M] sizes and rises; [J] shares, each with its basis | < 5 s |

Every command takes `--json`, `--host H` (repeatable), `--state DIR` (default `~/.hstack/disk-sources`, where
`readings.jsonl` keeps 30 days of censuses) and `--catalog FILE`.

**A census pass does not need to finish.** A walk past its bound (`--walk-seconds`, default 20) is recorded `null` with
its reason, never 0; its bound is multiplied by 4 at the next pass, up to `--max-walk-seconds`. A source not reached
before `--budget-seconds` carries its last reading with that reading's own date. Run `census` again and the residual
shrinks; run it hourly for rates (two readings at least half an hour apart; fewer read UNRATED, never 0).

**Reconciliation, the accuracy figure.** `unattributed = used - sum(private)`. Cloned bytes sit in no source's private
bytes, so half of the sources' `apparent - private` is shown as an upper bound of what clones occupy; the RESIDUAL is
what is left: unmeasured sources, snapshots, file-system metadata. A negative unattributed figure is over-counting by a
method, reported as such, never clipped.

## The catalogue: supply your own

The sources, the class rules and the optimizations are one JSON file, read in this order:

1. `--catalog FILE`;
2. `<state>/catalog.json` (default `~/.hstack/disk-sources/catalog.json`): the host's own, like the disk-runway
   recorder's host-local growers file;
3. the generic default shipped as `scripts/disk_sources_catalog.json` (managed by hstack: copy it, never edit it).

| Key | Shape |
|---|---|
| `hosts.<name>` | `kind: "local"`, `label`, `data_root` (`auto`: the macOS data volume where it exists, else `/`), `splits`: the folders whose children are each one source (`~` is the home folder; a split's ancestors are splits too; an absent split yields nothing) |
| `rules[]` | `glob` (fnmatch on the display path, `*` crosses `/`), `class` (SOURCE, REPORT, RECOMPUTABLE, CACHE, LOG, TRANSCRIPT, WORKTREE, CONTAINER, USER, SYSTEM), `owner`; first match wins, no match is UNCLASSED |
| `optimizations[]` | `id`, `title`, `executor`, `ai_pct` (above 0: nothing is free), `ai_basis`, `effect`: `kind` `share_of_sources` (one-off GiB = share x size) or `rate_cut` (GiB/h stopped = share x measured rise), `share`, `classes` and/or `globs`, `basis` |

A malformed catalogue is refused naming the file and the key (exit 1).

## Reading the tables

- **`(carried, N h old)`** beside a size: this census did not read that source again (its walk failed or was not
  reached, or its split's listing was cut); the size is the last one read, N hours ago. The reason is on stderr and in
  the `--json` row.
- **`>=` or "lower bounds"**: some entries could not be read, so the figure is at least that much. An optimization that
  sums such a size is marked "includes lower bounds": what it frees and its rank are understated.
- **The GiB/h column**: a source shows its signed net rate; a `Σ` class row sums the rises only (a falling source counts
  0 there), and reads `unrated` when none of its sources has a rate.
- **UNCLASSED rows**: propose a rule (glob, class, owner) for the host's catalogue; a source whose class cannot be told
  from its path stays UNCLASSED and is asked of its owner.
- **A large residual**: add a split where an unmeasured or slow tree hides, or raise `--max-walk-seconds`.
- **The optimize table**: recommend the one to three top rows with their GiB, AI % and executor. Never recommend
  deleting user data (USER class), model weights or anything `/clean-disk` lists under "Never"; size it only.
- Reading the tables is mechanical work: the cheapest model at low effort is enough.

Not yet ported from the reference consumer (hstack#5677): clone-share sampling, remote hosts, the runway-ledger
delegation, the forecast and its grades, and sampled effects (compression, log caps, cold files).
