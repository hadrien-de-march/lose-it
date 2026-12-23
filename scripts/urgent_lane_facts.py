#!/usr/bin/env python3
"""The urgent merge lane's base knobs and the PR facts it reads (``scripts/urgent_lane.py`` decides).

The knobs live under ``merge.urgent_lane`` in the BASE commit's ``.hstack.yaml``. The guarded merge
pins that commit (the PR's ``baseRefOid``) at admission and extracts it with ``git archive`` into a
private directory, the TRUSTED TREE; every knob, path and script below is read from that tree, never
from the PR checkout, so a PR can neither open the lane for itself nor change what the lane runs:

* ``enabled`` (default ``false``): off, the lane is invisible and every PR takes the normal gate;
* ``verifier`` (required when enabled): a repo-relative ``.py`` or ``.sh`` script the consumer
  supplies, run from the trusted tree as ``<verifier> <pr> <head sha> <row id> <incident URL>
  <base branch> <base sha>`` (the exact PR, head, ``Danger:`` row, incident, base branch and base
  commit that were admitted); it must check those values itself and exit 0 for the lane to merge;
* ``ledger`` (default ``~/.<repo.env_var_prefix, lower case>/state/urgent_lane/merges.jsonl``):
  the cap's ledger, ``~`` or absolute;
* ``incident_hook`` (optional): a repo-relative ``.py`` or ``.sh`` script run from the trusted tree
  after each lane merge with the same six arguments; it writes the merge onto the incident.
* ``review_workflow`` (default ``agent-pr-review.yml``, danger plan row H3): the manual Agent Review
  workflow dispatched on the PR right after each lane merge, so the merged diff is reviewed;
* ``fixer_hook`` (optional, row H3): a repo-relative ``.py`` or ``.sh`` script run from the checkout by
  ``urgent_lane_review.py tick`` when that review finds a HIGH or a MEDIUM, as ``<fixer> <pr> <head sha>
  <row id> <incident URL> <follow-up issue URL> <verdict URL>``; it hands the follow-up to a fixer.

Both scripts run with the trusted tree as their working directory; a ``.py`` one runs under
``python3 -I -B``, so neither its own directory nor the working directory is on ``sys.path``: a
verifier that imports a helper puts its own directory there, and that helper is the base's copy too.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

KNOB_KEYS = ("enabled", "verifier", "ledger", "incident_hook", "review_workflow", "fixer_hook")
DEFAULT_REVIEW_WORKFLOW = "agent-pr-review.yml"
WORKFLOW_FILE_RE = re.compile(r"[A-Za-z0-9_.-]+\.ya?ml")
SCRIPT_SUFFIXES = (".py", ".sh")
REVIEW_TITLE_RE = re.compile(r"^## Agent Review\b")
VERDICT_SHA_RE = re.compile(r"\*\*SHA:\*\*\s*`([0-9a-f]{7,40})`")
# The other verdict format the guarded merge accepts (hstack#651): posted as a PR review, its SHA often abbreviated.
PR_REVIEW_HEADER_RE = re.compile(r"^Automated [\w-]+/[\w-]+ review for #\d+")
PR_REVIEW_SHA_RE = re.compile(r"Reviewed SHA:\s*`([0-9a-f]{7,40})`")
# GitHub's compare API lists at most this many files and says nothing when it cuts the list.
COMPARE_FILES_LIMIT = 300


INCIDENT_URL_PATTERN = (r"https://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/\d+"
                        r"#issuecomment-(?P<comment>\d+)")
# The row id is opaque: everything between `Danger:` and the incident URL, the LAST token (`%`, spaces, `/` allowed).
# Only plain spaces separate, so a tab at an edge of the row id stays in it and is refused, never stripped.
DANGER_LINE_RE = re.compile(rf"^Danger: +(?P<row>[^ ](?:.*[^ ])?) +(?P<url>{INCIDENT_URL_PATTERN})$")
_INCIDENT_URL_RE = re.compile(f"^{INCIDENT_URL_PATTERN}$")


def danger_line_fault(line: str) -> str:
    """Name the rule a malformed ``Danger:`` line breaks: no valid last-token URL, a control character, or an empty
    row id."""
    tokens = line.removeprefix("Danger:").split()
    if not tokens or _INCIDENT_URL_RE.match(tokens[-1]) is None:
        return "has no valid incident URL as its last token (`Danger: <row id> <GitHub issue comment URL>`)"
    if not line.isprintable():
        return "carries a control character: only plain spaces separate `Danger:`, the row id and the incident URL"
    return "has an empty row id (`Danger: <row id> <GitHub issue comment URL>`)"


class FactError(Exception):
    """A knob or a fact the lane cannot read; the lane refuses rather than guess."""


@dataclass(frozen=True)
class Knobs:
    enabled: bool = False
    verifier: str = ""
    ledger: Path = Path()
    incident_hook: str = ""
    review_workflow: str = DEFAULT_REVIEW_WORKFLOW
    fixer_hook: str = ""


def _repo_script(value: object, key: str, source: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FactError(f"{source}: merge.urgent_lane.{key} must be a non-empty repo-relative path, got {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "\\" in value or path.suffix not in SCRIPT_SUFFIXES:
        raise FactError(f"{source}: merge.urgent_lane.{key} {value!r} must be a repo-relative "
                        f"{' or '.join(SCRIPT_SUFFIXES)} path without '..'")
    return str(path)


def _ledger(raw: dict[object, object], block: dict[object, object], source: str, home: Path) -> Path:
    value = block.get("ledger")
    if value is None:
        repo = raw.get("repo")
        prefix = repo.get("env_var_prefix") if isinstance(repo, dict) else None
        if not isinstance(prefix, str) or not prefix.strip():
            raise FactError(f"{source}: merge.urgent_lane.ledger is unset and repo.env_var_prefix is missing, "
                            "so the default ledger path cannot be named; set merge.urgent_lane.ledger")
        return home / f".{prefix.strip().lower()}" / "state" / "urgent_lane" / "merges.jsonl"
    if not isinstance(value, str) or not (value.startswith("~/") or value.startswith("/")):
        raise FactError(f"{source}: merge.urgent_lane.ledger must be an absolute or ~/ path, got {value!r}")
    return home / value[2:] if value.startswith("~/") else Path(value)


def _lane_block(raw: object, source: str) -> dict[object, object]:
    if not isinstance(raw, dict):
        raise FactError(f"{source}: expected a YAML mapping")
    merge = raw.get("merge", {})
    if not isinstance(merge, dict):
        raise FactError(f"{source}: `merge` must be a mapping, got {type(merge).__name__}")
    block = merge.get("urgent_lane", {})
    if not isinstance(block, dict):
        raise FactError(f"{source}: `merge.urgent_lane` must be a mapping, got {type(block).__name__}")
    unknown = sorted(str(key) for key in block if key not in KNOB_KEYS)
    if unknown:
        raise FactError(f"{source}: merge.urgent_lane has unknown keys {unknown}; allowed {list(KNOB_KEYS)}")
    return block


def parse_knobs(text: str, source: str, home: Path) -> Knobs:
    """The lane knobs of one base config text; empty text is a base without config (lane off)."""
    if not text.strip():
        return Knobs()
    import yaml

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise FactError(f"{source}: invalid YAML: {exc}") from exc
    block = _lane_block(raw, source)
    enabled = block.get("enabled", False)
    if not isinstance(enabled, bool):
        raise FactError(f"{source}: merge.urgent_lane.enabled must be true or false, got {enabled!r}")
    if not enabled:
        return Knobs()
    hook = block.get("incident_hook")
    return Knobs(True, _repo_script(block.get("verifier"), "verifier", source), _ledger(raw, block, source, home),
                 "" if hook is None else _repo_script(hook, "incident_hook", source),
                 *_review_knobs(block, source))


def _review_knobs(block: dict[object, object], source: str) -> tuple[str, str]:
    """``review_workflow`` and ``fixer_hook`` (danger plan row H3), checked like the other knobs."""
    workflow = block.get("review_workflow", DEFAULT_REVIEW_WORKFLOW)
    if not isinstance(workflow, str) or WORKFLOW_FILE_RE.fullmatch(workflow) is None:
        raise FactError(f"{source}: merge.urgent_lane.review_workflow must be a workflow file name such as "
                        f"{DEFAULT_REVIEW_WORKFLOW!r}, got {workflow!r}")
    fixer = block.get("fixer_hook")
    return workflow, "" if fixer is None else _repo_script(fixer, "fixer_hook", source)


def review_knobs(text: str, source: str, home: Path) -> Knobs | None:
    """The knobs the post-merge review reads, even with the lane switched off since a lane merge: ``None`` when
    the config has no ``merge.urgent_lane`` block, or no ledger path can be named (nothing was ever recorded)."""
    if not text.strip():
        return None
    import yaml

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise FactError(f"{source}: invalid YAML: {exc}") from exc
    block = _lane_block(raw, source)
    if not block:
        return None
    knobs = parse_knobs(text, source, home)
    if knobs.enabled:
        return knobs
    repo = raw.get("repo") if isinstance(raw, dict) else None
    if block.get("ledger") is None and not (isinstance(repo, dict) and repo.get("env_var_prefix")):
        return None
    return Knobs(False, "", _ledger(raw, block, source, home), "", *_review_knobs(block, source))


def run(argv: list[str], *, cwd: Path | None = None) -> str:
    """stdout of a command that must succeed; its stderr names the failure otherwise."""
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False, timeout=120)
    if proc.returncode != 0:
        raise FactError(f"`{' '.join(argv[:4])} ...` failed (exit {proc.returncode}): {proc.stderr.strip()[:300]}")
    return proc.stdout


#: GitHub's collaborator permissions (``repos/{repo}/collaborators/{login}/permission``) that write to a repository.
WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})
#: Every answer of that API; any other answer is an unreadable fact, never "no permission".
_PERMISSIONS = WRITE_PERMISSIONS | {"triage", "read", "none"}
_LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*(?:_[A-Za-z0-9]+)?")


def gh_permission(path: str) -> object:
    """``gh api <path>``'s ``permission`` (the tick's read; the board reads through its own cached reader)."""
    return run(["gh", "api", path, "--jq", ".permission"]).strip()


def permission_reader(repo: str, ask: Callable[[str], object] = gh_permission) -> Callable[[str], str]:
    """``login`` -> its collaborator permission on ``repo``, each login asked once per reader (row H3).

    The lane's own copy of ``_deferral_theme_sections.repo_permission``: the lane reads only files a Danger PR cannot
    edit (``urgent_lane.LANE_GATE_PATHS``), and it grants no login without asking. A failed read or an answer GitHub
    never gives raises :class:`FactError`, so a broken lookup is never read as a writer, nor hidden as a reader.
    """
    seen: dict[str, str] = {}

    def permission(login: str) -> str:
        if login not in seen:
            if _LOGIN_RE.fullmatch(login) is None:
                raise FactError(f"author {login!r} is not a GitHub login, so its permission on {repo} is unknown")
            answer = ask(f"repos/{repo}/collaborators/{login}/permission")
            if not isinstance(answer, str) or answer not in _PERMISSIONS:
                raise FactError(f"{repo}: the collaborator permission of {login!r} reads {answer!r}, not one of "
                                f"{sorted(_PERMISSIONS)}")
            seen[login] = answer
        return seen[login]

    return permission


def base_file(root: Path, ref: str, path: str) -> str:
    """A file of the base ref, or "" when the base does not carry it (the merge janitor's candidate hint)."""
    if not run(["git", "ls-tree", "--name-only", ref, "--", path], cwd=root).strip():
        return ""
    return run(["git", "show", f"{ref}:{path}"], cwd=root)


def tree_file(tree: Path, path: str) -> str:
    """A file of the trusted base tree, or "" when the base does not carry it."""
    target = tree / path
    return target.read_text(encoding="utf-8") if target.is_file() else ""


def trusted_script(tree: Path, path: str, base_sha: str) -> Path:
    """A consumer script inside the trusted tree; a missing one, or one that resolves out of it, refuses."""
    root = tree.resolve()
    script = (root / path).resolve()
    if not script.is_relative_to(root) or not script.is_file():
        raise FactError(f"trusted tree: {path} is not a file inside the base tree of {base_sha[:12]} "
                        f"({root}); the lane never runs a copy from the PR checkout")
    return script


def rendered_paths(tree: Path) -> set[str]:
    """Every path hstack renders into this repository, per the base's ``.hstack-rendered-hashes.json``."""
    text = tree_file(tree, ".hstack-rendered-hashes.json")
    if not text.strip():
        return set()
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise FactError(f"base .hstack-rendered-hashes.json is not JSON: {exc}") from exc
    files = data.get("files", data) if isinstance(data, dict) else None
    if not isinstance(files, dict):
        raise FactError("base .hstack-rendered-hashes.json is not a mapping of paths")
    return {str(path) for path in files}


MAX_LINK_HOPS = 40


def _walk_links(root: Path, path: str) -> set[str]:
    """Every in-tree link ``path`` traverses (a directory link included, through a chain), and its real path.

    Each component is followed by hand, so an intermediate link (``bin`` -> ``usr/bin`` under a
    verifier ``bin/verify.sh``) is frozen as well as the final file; an absolute link, a link that
    leaves the tree or a link loop refuses, since the lane cannot see what such a path really runs.
    """
    seen: set[str] = set()
    pending, current, hops = list(PurePosixPath(path).parts), root, 0
    while pending:
        part = pending.pop(0)
        current = current.parent if part == ".." else current if part == "." else current / part
        if not current.is_relative_to(root):
            raise FactError(f"scope: lane gate path {path} leaves the base tree at {current}")
        if current.is_symlink():
            hops += 1
            link = PurePosixPath(os.readlink(current))
            if link.is_absolute() or hops > MAX_LINK_HOPS:
                raise FactError(f"scope: lane gate path {path} goes through link {current} -> {link}, "
                                "absolute or past the link-hop bound")
            seen.add(current.relative_to(root).as_posix())
            pending, current = [*link.parts, *pending], current.parent
    return seen | {current.relative_to(root).as_posix()}


def in_tree_targets(tree: Path, paths: set[str]) -> set[str]:
    """Every in-tree link and real file behind the gate paths in ``paths``, relative to the trusted tree.

    A gate path that is an in-tree link (hstack's ``scripts/urgent_lane.py`` points at
    ``templates/scripts/urgent_lane.py``) is edited through its target or through any link on the
    way, so all of them are frozen. Resolving the links of the base tree, rather than listing targets
    by hand, keeps a new link from reopening that hole.
    """
    root = tree.resolve()
    targets: set[str] = set()
    for path in paths:
        targets |= _walk_links(root, path)
    return targets


def changed_paths(repo: str, base_sha: str, head: str) -> set[str]:
    """Every path the admitted head changes since its merge base with the admitted base, both sides of a rename.

    Read from the compare API of the two COMMITS, never from the PR's files API: that one answers for whatever
    head the PR has at the moment of the read, so a head swapped for the length of the read would be judged in
    place of the admitted one. The compare API cuts its list at :data:`COMPARE_FILES_LIMIT` files without saying
    so, and a lane gate path could hide past the cut, so a list that long refuses.
    """
    where = f"{repo} {base_sha[:12]}...{head[:12]}"
    answer = json.loads(run(["gh", "api", f"repos/{repo}/compare/{base_sha}...{head}"]) or "{}")
    files = answer.get("files") if isinstance(answer, dict) else None
    if not isinstance(files, list) or not all(isinstance(f, dict) and isinstance(f.get("filename"), str)
                                          for f in files):
        raise FactError(f"{where}: the compare API returned no list of named files")
    if len(files) >= COMPARE_FILES_LIMIT:
        raise FactError(f"{where}: the compare API listed {len(files)} files, its limit is {COMPARE_FILES_LIMIT}; "
                        "the lane refuses a diff it cannot see whole")
    paths = {f[key] for f in files for key in ("filename", "previous_filename") if isinstance(f.get(key), str)}
    if not paths:
        raise FactError(f"{where}: the compare API listed no changed path")
    return paths


def head_verdicts(comments: list[object], head: str) -> int:
    """How many Agent Review verdicts name this head, in either format the guarded merge accepts."""
    count = 0
    for comment in comments:
        body = comment.get("body") if isinstance(comment, dict) else None
        if not isinstance(body, str):
            continue
        for title, sha_line in ((REVIEW_TITLE_RE, VERDICT_SHA_RE), (PR_REVIEW_HEADER_RE, PR_REVIEW_SHA_RE)):
            if title.match(body.lstrip()):
                count += any(head.startswith(sha) for sha in sha_line.findall(body))
    return count


def flat_comments(path: Path) -> list[object]:
    """The gate's snapshot of the PR's issue comments and PR reviews (a list of lists, or one flat list)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise FactError(f"{path}: expected a JSON list of comments")
    if data and all(isinstance(page, list) for page in data):
        return [item for page in data for item in page]
    return data
