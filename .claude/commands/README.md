# templates/claude/commands

Shared slash-command templates intended for `<consuming-repo>/.claude/commands/`.

## Status

This surface is still under migration from older repo-specific command sets. To
keep downstream repos safe, `hstack sync` now fails closed if any plain-text
`claude` template still contains unresolved donor-specific references such as
legacy repo names, env vars, worktree paths, or agent names.

That means:

- Parameterized `claude` templates render normally.
- Legacy plain-text command files that still contain donor-specific tokens do
  not sync silently.
- Consumers should keep `templates.claude: false` until the specific commands
  they need are converted to portable templates.

## Migration Target

Each command should either:

- become a real `.md.j2` template with values sourced from `.hstack.yaml`, or
- remain a plain `.md` file only if it is already repo-agnostic.

The portability bar is simple: syncing this group must never install commands
that assume one specific donor repo, one specific agent roster, or one specific
local path layout.
