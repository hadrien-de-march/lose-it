"""Tell a Codex session which procedure a short operator request names, when the prompt is submitted.

Registered as the Codex UserPromptSubmit hook by ``.codex/hooks.json``. The vocabulary is never copied here: it is read
from ``CLAUDE.md`` (the trigger lines and the "When the user says" table) and from the names and front-matter aliases of
``.claude/commands/*.md``. A match adds one line of context naming the file to read, so ``kpi``, ``backlog`` or
``retro`` reaches its manual. The hook only advises: a failure is told to the agent and on stderr, and the prompt always
goes through. ``agent_rules.codex_prompt_hook: off`` in ``.hstack.yaml`` turns it off (default on).
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMANDS = Path(".claude/commands")
POLICY = Path("CLAUDE.md")
SWITCH = "codex_prompt_hook"
QUOTED = re.compile(r'"([^"\n]+)"')
#: `- When the user says "a", "b" or "c" ...`: only the phrases listed right after "says" are triggers, never a later
#: quotation of the same line.
SAYS = re.compile(r'- When the (?:user|operator) says ((?:"[^"\n]+"(?:,? or |, )?)+)')
LINK = re.compile(r"\]\(([A-Za-z0-9_.][A-Za-z0-9_./-]*)(?:#[^)]*)?\)")
#: `<X>` anywhere in a phrase, or a final ` N`, stands for a number.
SLOT = re.compile(r"<[A-Za-z]+>|(?<= )N$")
MARK = "\0"
COUNT = "[1-9][0-9]*"
#: What may follow a command's name: a PR number, a count, a duration, or options. Any other word makes it prose.
SCOPE = re.compile(r"#?[1-9][0-9]*|[1-9][0-9]*[smhd]|--[a-z][a-z0-9-]*(?:[= ].*)?")


@dataclass(frozen=True)
class Trigger:
    """The phrases of one line of the policy, and the file (or ``CLAUDE.md:<line>``) that holds their procedure."""

    phrases: tuple[str, ...]
    source: str


def normalize(phrase: str) -> str:
    """Case, spacing, the typographic apostrophe and final punctuation do not change a request."""
    return " ".join(phrase.casefold().replace("\u2019", "'").split()).rstrip(".?!")


def triggers(policy: str) -> list[Trigger]:
    """Every trigger line of the policy text, in order. The first match wins, so a repository's own lines, written
    above the managed block, come before the shared ones."""
    found: list[Trigger] = []
    in_table = False
    for number, line in enumerate(policy.splitlines(), 1):
        in_table = line.startswith("|") and (in_table or line.startswith("| When the user says"))
        cells = line.split("|") if in_table else []
        target = ""
        if len(cells) > 2:
            spoken, target = cells[1], cells[2]
        elif says := SAYS.match(line):
            spoken, target = says.group(1), line
        elif line.startswith("- **") and "** \u2192" in line:
            spoken = line.partition("** \u2192")[0]
        elif re.fullmatch(r'### "[^"]+" trigger', line):
            spoken = line
        else:
            continue
        link = LINK.search(target)
        found.append(Trigger(tuple(QUOTED.findall(spoken)), link.group(1) if link else f"{POLICY}:{number}"))
    return found


def phrase_matches(prompt: str, phrase: str) -> bool:
    """The whole request is the phrase, a number standing in each slot; a ``/command`` phrase also takes arguments."""
    if phrase.startswith("/") and prompt.split(maxsplit=1)[0].casefold() == phrase.casefold():
        return True
    pattern = re.escape(normalize(SLOT.sub(MARK, phrase))).replace(re.escape(MARK), COUNT)
    return bool(pattern) and re.fullmatch(pattern, normalize(prompt)) is not None


def aliases(command: Path) -> list[str]:
    """The ``aliases: [...]`` of a command file's front matter; none without front matter."""
    lines = command.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line.startswith("aliases:"):
            return [first or second for first, second in re.findall(r'"([^"]+)"|\'([^\']+)\'', line)]
    return []


def names_match(prompt: str, names: set[str]) -> bool:
    """The request is one of the names (dashes or spaces), alone or with a scope, or opens with ``/name``/``$name``."""
    word = prompt.split(maxsplit=1)[0]
    if word[0] in "/$":
        return word[1:].casefold() in names
    request = normalize(prompt)
    for spelling in names | {name.replace("-", " ") for name in names}:
        if request == spelling:
            return True
        if request.startswith(f"{spelling} ") and SCOPE.fullmatch(request[len(spelling) + 1:]):
            return True
    return False


def command_files(root: Path) -> list[Path]:
    """The repository's command playbooks, in name order."""
    return [path for path in sorted((root / COMMANDS).glob("*.md")) if path.stem != "README"]


def policy_triggers(root: Path) -> list[Trigger]:
    """The trigger lines of the repository's ``CLAUDE.md``; none when it has no such file."""
    policy = root / POLICY
    return triggers(policy.read_text(encoding="utf-8")) if policy.is_file() else []


def reference(prompt: str, root: Path) -> str | None:
    """The procedure ``prompt`` names, or None. A prompt of several lines is a document: its quoted words stay data."""
    text = prompt.strip()
    if not text or "\n" in text:
        return None
    for trigger in policy_triggers(root):
        if any(phrase_matches(text, phrase) for phrase in trigger.phrases):
            return trigger.source
    for command in command_files(root):
        if names_match(text, {command.stem.casefold(), *map(str.casefold, aliases(command))}):
            return command.relative_to(root).as_posix()
    return None


def present(source: str, root: Path) -> bool:
    """Whether the file a trigger names is in this checkout."""
    return (root / source.partition(":")[0]).is_file()


def enabled(root: Path) -> bool:
    """``agent_rules.codex_prompt_hook`` of ``.hstack.yaml``, on when absent. PyYAML is loaded only for a file that
    names the key."""
    path = root / ".hstack.yaml"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if SWITCH not in text:
        return True
    import yaml

    try:
        config = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ValueError(f"{path} is not valid YAML: {error}") from error
    rules = config.get("agent_rules") if isinstance(config, dict) else None
    value = rules.get(SWITCH, True) if isinstance(rules, dict) else True
    if not isinstance(value, bool) and value not in ("on", "off"):
        raise ValueError(f"{path}: `agent_rules.{SWITCH}` must be on or off, got {value!r}")
    return value not in (False, "off")


def note(event: object, root: Path) -> str | None:
    """The context line for one hook event, None when the request names no procedure or the routing is off."""
    prompt = event.get("prompt") if isinstance(event, dict) else None
    if not isinstance(event, dict) or event.get("hook_event_name") != "UserPromptSubmit" or not isinstance(prompt, str):
        raise ValueError("expected a UserPromptSubmit event with a text prompt")
    source = reference(prompt, root) if enabled(root) else None
    if source is None:
        return None
    if not present(source, root):
        absent = (f"hstack prompt routing: this request names the procedure {source}, which is absent from this "
                  f"checkout. Say so, and follow what {POLICY} says about it.")
        print(absent, file=sys.stderr)
        return absent
    return (f"hstack prompt routing: this request names the procedure {source}. Read it completely before acting, and "
            "follow it. The operator's scope and authorizations still apply.")


def main() -> int:
    try:
        text = note(json.loads(sys.stdin.read()), ROOT)
    except (ImportError, OSError, ValueError) as error:
        text = (f"hstack prompt routing failed in {ROOT}: {type(error).__name__}: {error}. If this request is a "
                f"trigger word of {POLICY}, read the procedure it names yourself.")
        print(text, file=sys.stderr)
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
