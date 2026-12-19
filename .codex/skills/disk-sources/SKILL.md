---
name: disk-sources
description: Use when the user asks which sources fill a host's disk (worktrees, caches, containers, logs, transcripts, user data), how fast each grows, or which standard optimization frees the most disk per AI %. Measures and ranks only; it never deletes or moves anything.
---

# Disk sources

A measured, read-only census of every source that fills a host's disk, reconciled to the volume, and the catalogue's
standard optimizations ranked by GiB per AI %.

## Source of truth

Read `.claude/commands/disk-sources.md` completely before running it. Despite its path, that command is canonical for
every agent runtime. The census is `scripts/disk_sources.py` (Python standard library, read-only).

## Command

```bash
python3 scripts/disk_sources.py census      # every source per host, in private bytes, reconciled to the volume
python3 scripts/disk_sources.py optimize    # the catalogue's optimizations ranked by GiB per AI %
```

Every figure is tagged measured or judged. The executors the ranking names do the reclaim, through their own gates;
this skill never deletes, moves, compresses or prunes anything.
