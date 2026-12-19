"""The TEXT of the canonical-findings tracker a consumer sync redirect appends to.

hstack#4841 replaced one hstack issue per canonical finding per consumer with
one issue per RELEASE ("Canonical findings from the <V> consumer sync
reviews"); that still opened one issue per release. Every consumer sync PR now
appends ONE comment to the single open tracker that ``sync_redirect_tracker``
finds or files:

    ## <consumer> #<pr>                      (part k/n when it is split)
    <!-- hstack:sync-redirect-section pr=<url> head=<sha> part=k/n digest=<d> -->

    Source PR: <url>
    Head: `<sha>`
    Release: <the hstack version the consumer PR pins>

    <one marker-led block per finding, exactly the per-entry body the filer
     wrote before, so the merge gate's matcher reads it unchanged>

This module holds the TEXT of that tracker and its sections, with no gh call
of its own. The section marker sits at a fixed POSITION (line 1 of the
comment), so a reviewer text quoting it elsewhere never makes a rerun skip its
own section. It carries a digest of the part's findings (round 2): a later
review of the SAME head that changed a finding yields a new marker, so its part
is appended rather than skipped behind the stale text.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable

# GitHub refuses a comment body over 65536 characters; the margin covers the
# heading and marker lines of each part.
COMMENT_BUDGET = 60000


def tracker_body() -> str:
    """The body of a new tracker; the findings live in its comments."""
    return (
        "Canonical Agent Review findings that consumer `hstack sync` PRs redirected "
        "upstream (REDIRECT_TO_HSTACK). One open tracker holds every release: it "
        "replaces the per-release issues of hstack#4841.\n\n"
        "Each consumer sync redirect appends one comment `## <consumer> #<pr>` "
        "holding its findings, one block per finding: the path with its line, "
        "the reviewer title and the reviewer text, under a `Release:` line naming "
        "the hstack version the consumer pinned. The consumer merge gate verifies "
        "its `HStack sync Agent Review redirected to hstack#<N>` audit comment "
        "against those blocks. A rerun for the same PR head appends nothing. Once "
        "this issue is closed, the next redirect files a fresh tracker.\n"
    )


def duplicate_release_issue_note(kept: int) -> str:
    """The closing comment of a tracker that lost the creation race (hstack#4974)."""
    return (
        f"Duplicate of #{kept}: another consumer sync created it at the same time. "
        "This issue holds no findings; they are filed on the older one (hstack#4974)."
    )


def settle_release_issue(
    name: str,
    *,
    find: Callable[[], tuple[int, str] | None],
    create: Callable[[], tuple[int, str]],
    close: Callable[[int, str], object],
) -> tuple[int, str]:
    """The tracker ``name`` a sync files to: the open one of its title, else the one it opens (hstack#4974).

    The lookup and the create are two gh calls, so two syncs can
    both find none and both create. Re-listing after the create and keeping the
    OLDEST sends both to one thread: the earlier creator sees only its own
    issue, the later one sees both and closes its own as a duplicate. A re-list
    that does not show the new issue yet keeps it unless it shows an older one.
    """
    existing = find()
    if existing:
        print(f"Reusing the open \"{name}\" issue: {existing[1]}")
        return existing
    created = create()
    print(f"Created the \"{name}\" issue: {created[1]}")
    relisted = find()
    if relisted is None or relisted[0] >= created[0]:
        return created
    close(created[0], duplicate_release_issue_note(relisted[0]))
    print(f"Another sync created {relisted[1]} first: closed hstack#{created[0]} as its duplicate")
    return relisted


def hstack_version_from_config(text: str, source: str) -> str:
    """The top-level ``hstack_version`` pin of a ``.hstack.yaml`` text, read by the YAML parser.

    Parsed, not matched by a line regex, so any valid layout reads (a comment
    after the key, the value on the next line: hstack#4912). A parse error, a
    non-mapping or a missing or non-string pin is refused, naming ``source``.
    """
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError(f"cannot read {source}: PyYAML is not installed ({exc})") from exc
    try:
        config = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise RuntimeError(f"cannot parse {source}: {exc}") from exc
    version = config.get("hstack_version") if isinstance(config, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise RuntimeError(
            f"no hstack_version line in {source} with a non-empty string pin (observed {version!r}): "
            "each section names the pinned hstack version, so the redirect cannot write it. "
            "Pass --hstack-version <V> to state it."
        )
    return version.strip()


def part_digest(blocks: list[str]) -> str:
    """The digest of one part's finding blocks: a changed finding changes it."""
    return hashlib.sha256("\n".join(blocks).encode("utf-8")).hexdigest()[:16]


def section_marker(pr_url: str, head_sha: str, part: int, total: int, digest: str) -> str:
    """The line-1 marker by which a rerun recognises a part it already appended, text included."""
    return (
        f"<!-- hstack:sync-redirect-section pr={pr_url} head={head_sha} "
        f"part={part}/{total} digest={digest} -->"
    )


def comment_marker(comment_body: str) -> str:
    """Line 1 of ``comment_body``: where a section carries its marker, by position."""
    lines = comment_body.split("\n")
    return lines[1].strip() if len(lines) > 1 else ""


def _pack_blocks(blocks: list[str]) -> list[list[str]]:
    """``blocks`` packed in order into parts under ``COMMENT_BUDGET``; a block is never cut."""
    parts: list[list[str]] = [[]]
    size = 0
    for block in blocks:
        if parts[-1] and size + len(block) > COMMENT_BUDGET:
            parts.append([])
            size = 0
        parts[-1].append(block)
        size += len(block) + 1
    return parts


def section_comments(
    consumer: str, pr_number: int, pr_url: str, head_sha: str, blocks: list[str], release: str
) -> list[str]:
    """The comments one consumer PR head appends, each led by its heading and marker, naming its ``release``."""
    parts = _pack_blocks(blocks)
    total = len(parts)
    comments: list[str] = []
    for index, part in enumerate(parts, start=1):
        suffix = f" (part {index}/{total})" if total > 1 else ""
        comments.append(
            f"## {consumer} #{pr_number}{suffix}\n"
            f"{section_marker(pr_url, head_sha, index, total, part_digest(part))}\n\n"
            f"Source PR: {pr_url}\nHead: `{head_sha}`\nRelease: {release}\n\n" + "\n".join(part)
        )
    return comments
