"""Resolve the owner agent slug of a codex:fix issue (JSON on stdin) for ``codex-fix-issue.sh``.

usage: codex_fix_issue_owner.py REPO_ROOT DAEMON_AGENT < issue.json
Moved verbatim out of the script's ``issue_owner_slug`` for the size cap (#1489); prints the slug, or an
empty line when no candidate matches.
"""
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]).resolve() / "scripts"))

from codex_own_pr.state import canonical_agent_slug


def normalize(raw: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", raw.strip().lower())).strip("-")


def configured_roster(repo_root: Path) -> set[str]:
    config_path = repo_root / ".hstack.yaml"
    if not config_path.is_file():
        return set()

    roster: set[str] = set()
    in_agents = False
    for raw_line in config_path.read_text(encoding="utf-8").splitlines():
        if not in_agents:
            if raw_line.strip() == "agents:":
                in_agents = True
            continue
        if raw_line and not raw_line.startswith((" ", "\t")):
            break
        match = re.match(r"^\s+([A-Za-z0-9_-]+):\s*(.+?)\s*$", raw_line)
        if match is None:
            continue
        value = normalize(match.group(2).strip().strip("'\""))
        if value and value != "{}":
            roster.add(value)
    return roster


def strip_markdown(raw: str) -> str:
    return raw.replace("`", "").replace("*", "").strip()


def agent_table_rows(text: str) -> list[list[str]]:
    """The cells of each row of the AGENTS.md agent table that has at least four columns."""
    rows: list[list[str]] = []
    in_table = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not in_table:
            if stripped == "| Agent | Codename | Role | Slash Command |":
                in_table = True
            continue
        if not stripped:
            break
        if stripped.startswith("|-------"):
            continue
        if not stripped.startswith("|"):
            break
        cells = [strip_markdown(cell) for cell in stripped.strip("|").split("|")]
        if len(cells) >= 4:
            rows.append(cells)
    return rows


def documented_agent_aliases(repo_root: Path, roster: set[str]) -> dict[str, str]:
    agents_path = repo_root / "AGENTS.md"
    if not agents_path.is_file():
        return {}

    aliases: dict[str, str] = {}
    for cells in agent_table_rows(agents_path.read_text(encoding="utf-8")):
        slash_slug = normalize(cells[3].lstrip("/"))
        if not slash_slug:
            continue
        if roster and slash_slug not in roster:
            continue
        for candidate in (cells[0], cells[1], cells[3], cells[3].lstrip("/")):
            alias = normalize(candidate)
            if alias:
                aliases[alias] = slash_slug
    return aliases


def body_candidates(body: str) -> list[str]:
    candidates: list[str] = []
    patterns = (
        r'(?im)^(?:owner|owner agent|responsible agent|agent)\s*:\s*([^\n]+)$',
        r'(?im)^-\s*(?:owner|owner agent|responsible agent|agent)\s*:\s*([^\n]+)$',
        r'(?im)^/\s*(?:owner|agent)\s+([^\n]+)$',
        r'(?im)"owner"\s*:\s*"([^"]+)"',
        r"(?im)'owner'\s*:\s*'([^']+)'",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, body):
            candidates.append(match.group(1))
    return candidates


repo_root = Path(sys.argv[1]).resolve()
daemon_agent = normalize(sys.argv[2])
issue = json.load(sys.stdin)
roster = configured_roster(repo_root)
if daemon_agent:
    roster.add(daemon_agent)
aliases = documented_agent_aliases(repo_root, roster)

env_owner = canonical_agent_slug(
    str(repo_root), os.environ.get("HSTACK_CODEX_FIX_OWNER_AGENT", "")
)
if env_owner:
    print(env_owner)
    raise SystemExit

candidates: list[str] = []
for label in issue.get("labels") or []:
    label_name = str(label.get("name", ""))
    candidates.append(label_name)
body = str(issue.get("body") or "")
candidates.extend(body_candidates(body))

for raw_candidate in candidates:
    candidate = normalize(raw_candidate)
    if not candidate:
        continue
    if candidate in roster:
        print(candidate)
        raise SystemExit
    if candidate in aliases:
        print(aliases[candidate])
        raise SystemExit
    for prefix in ("owner", "agent", "responsible-agent"):
        prefix_token = f"{prefix}-"
        if candidate.startswith(prefix_token):
            suffix = candidate.removeprefix(prefix_token)
            if suffix in roster:
                print(suffix)
                raise SystemExit
            if suffix in aliases:
                print(aliases[suffix])
                raise SystemExit

print("")
