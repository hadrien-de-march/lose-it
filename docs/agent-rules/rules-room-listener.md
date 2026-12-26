# Full rules: Room listener contract

Read this file before you arm or re-arm a listener, and before your first route, hand-off or forward of a session, and again after a compaction. `hstack sync` renders it from hstack's `templates/agent-rules/`: change it upstream, never here. "This block" and "this file" in a rule below mean the hstack managed block of `CLAUDE.md`, which carries the core of each rule and points here.

This repository declares no `room:` block in `.hstack.yaml`, so no listener contract binds its sessions.
