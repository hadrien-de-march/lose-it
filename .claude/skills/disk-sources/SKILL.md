---
name: disk-sources
description: "Use when the user asks which sources fill a host's disk, how fast each grows, or which standard optimization frees the most disk per AI %. A read-only census in private bytes, reconciled to the volume; it never deletes anything (reclaiming is /clean-disk)."
---

# Disk sources

Read `.claude/commands/disk-sources.md` completely and follow it. In short:

```bash
python3 scripts/disk_sources.py census      # every source per host, in private bytes, reconciled to the volume
python3 scripts/disk_sources.py optimize    # the catalogue's optimizations ranked by GiB per AI %
```

It measures and ranks only; the executors it names apply, through their own gates.
