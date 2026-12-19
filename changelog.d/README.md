# `changelog.d/` — per-PR changelog fragments

PRs add **one fragment file per change** here instead of editing
`## [Unreleased]` directly in `CHANGELOG.md`. The release-bump PR
runs `python3 scripts/changelog_fragments.py --collect` to fold every
fragment into the changelog and delete the consumed files.

## Why fragments

Every PR's direct edit to the same `## [Unreleased]` block conflicts
with every other in-flight PR. Fragments give each PR its own file ->
no conflicts. See [hstack#238].

[hstack#238]: https://github.com/hadrien-de-march/hstack/issues/238

## File naming

```
changelog.d/<short-slug>.<section>.md
```

- `<short-slug>` — short kebab-case, conventionally `<pr-number>-<topic>`
  (e.g. `233-medium-deferral`, `238-changelog-fragments`).
- `<section>` — one of: `added`, `changed`, `fixed`, `removed`,
  `deprecated`, `security` (lowercased Keep-a-Changelog sections).
- The body is paste-ready markdown bullet content. Typically a single
  `- ...` block.

A typo in the section (e.g. `.add.md` instead of `.added.md`) would
silently drop the entry, so CI runs `--check` to catch them.

## Lifecycle

1. **PR author / agent** drops a fragment file in `changelog.d/`.
2. **Release-bump PR** runs:
   ```
   python3 scripts/changelog_fragments.py --collect
   python3 scripts/changelog_fragments.py --release <version>
   ```
   `--collect` folds fragments into `## [Unreleased]` and deletes the
   consumed files. `--release` renames the heading to
   `## [<version>] — <YYYY-MM-DD>` and inserts a fresh empty
   `## [Unreleased]` above.
3. The bump PR commits the modified `CHANGELOG.md` and the deleted
   fragment files together, so the release artifact carries the
   collected entries while the source-of-truth fragments live only
   in the PR history.

## What goes here vs. the changelog

- **Behavior change a downstream consumer might care about** ->
  fragment.
- **Internal refactor with no observable effect** -> no fragment
  (the commit message + PR description are sufficient).
- **Bug fix** -> fragment under `fixed`.
- **New flag, new template, new script** -> fragment under `added`.

When in doubt, write a fragment — too much detail in the changelog
beats silent drift.

## Quick reference

```bash
# Validate every fragment (CI uses this).
python3 scripts/changelog_fragments.py --check

# Fold fragments into CHANGELOG.md without cutting a release.
python3 scripts/changelog_fragments.py --collect

# Cut a release: rename [Unreleased] -> [0.7.8] - 2026-04-25 and
# add a fresh empty [Unreleased] above.
python3 scripts/changelog_fragments.py --release 0.7.8

# Override paths for one-off testing.
python3 scripts/changelog_fragments.py --collect \
    --changelog /tmp/CHANGELOG.md \
    --fragments-dir /tmp/changelog.d
```
