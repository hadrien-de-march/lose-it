"""What ``source_hygiene.py`` refuses in source text: one entry per kind, with its reason and what to write instead.

A pattern that cannot tell residue from the text of a product stays silent: a user who says something, a model that
returns something, a round of a game and a web route are ordinary subjects. A tool's name, a model id, a provenance
field and a stable identifier stay legal. Each pattern reads one block of words (``source_hygiene_text.py``) with its
line breaks turned into spaces.
"""

from __future__ import annotations

import re
from typing import NamedTuple

NOTES = ("comment", "docstring")
PROSE = (*NOTES, "doc")
WORDS = (*PROSE, "string")
EVERYWHERE = (*WORDS, "code")


class Rule(NamedTuple):
    """The parts of a file one pattern is looked for in, and the pattern."""

    parts: tuple[str, ...]
    pattern: re.Pattern[str]


class Category(NamedTuple):
    """One kind of residue: a cheap test that every match passes, its rules, and both sentences."""

    hint: re.Pattern[str]
    rules: tuple[Rule, ...]
    reason: str
    instead: str


def _any(*patterns: str, flags: int = re.IGNORECASE) -> re.Pattern[str]:
    return re.compile("|".join(patterns), flags)


#: A word right after a quote is spoken about, and one after a hyphen is part of a library's name.
USED = r"(?<![-.\w\"'`“‘])"
#: A sentence that starts so describes what the program does, not what somebody once said.
CONDITION = "".join(rf"(?<!\b{word}{the})" for word in ("if", "when", "whenever", "once", "until", "after", "unless")
                    for the in (" ", " the ", " an ", " a "))
#: Who gives orders to the authors. A user, an owner or a customer is a subject of the product.
LEADER = r"\b(?:operator|founder)s?(?:'s)?\b"
#: What stands between that person and the quoted words: one clause, without another quote.
CLAUSE = r"[^\"“”;]"
OPENING = r"\s*\**(?<![\w\"“])[\"“](?=[^\W\d_])"
QUOTED = r"[^\"”<>{}|`=\\]+[\"”]"
FIVE_WORDS = r"(?=(?:[^\s\"”<>{}|`=\\]+\s+){4})"
QUOTE = OPENING + FIVE_WORDS + QUOTED
#: After a dated marker a short quote may be the title of the option that was chosen; italics or length say it is talk.
TALK = r"(?:\s*\*+[\"“](?=[^\W\d_])" + FIVE_WORDS + QUOTED + "|" + OPENING + r"(?=[^\"”]{61})" + QUOTED + ")"
SHORT_QUOTE = OPENING + r"(?=[^\s\"”<>{}|`=\\]+\s)" + QUOTED
SPOKE = r"(?:said|wrote|replied|answered|asked|ordered|insisted|complained)"
ASSISTANT = (r"\b(?:claude(?: code)?|codex|grok|gemini|copilot|chatgpt|gpt-[\d.]+|"
             r"(?:claude )?(?:opus|sonnet|haiku|fable)(?: [\d.]+)?)")
MANUAL = r"[`\"]{0,2}\b(?:CLAUDE|AGENTS|CODEX|GEMINI|GROK)\.md\b[`\"]{0,2}"
RULES_OF = r"(?:the (?:rules?|text) (?:of|in) )?"
#: Where a path of the machine can start: not inside a longer path or a web address, nor after the verb of a request.
START = r"(?<![^\s\"'`“(=:,\[|])(?<!GET )(?<!PUT )(?<!POST )(?<!PATCH )(?<!DELETE )"
#: Names a manual invents, accounts of machines, and the pages a web application has under ``/Users/``.
NOBODY = (r"(?i:runner|admin\w*|shared|public|default|guest|root|me|you|user\w*|your\w*|my[-_]?(?:user)?(?:name)?|name|"
          r"some(?:one|body)|operator|owner|dev|developer|example|test\w*|alice|bob|carol|jane|john|"
          r"j(?:ohn|ane)?[._-]?doe|foo|bar|\w|xxx?|"
          r"index|list|search|edit|create|new|delete|details|login|logout|register|profile|settings|roles?)")
HOME = START + rf"/Users/(?!{NOBODY}(?![\w-]|\.\w))"
#: Folders a person's home holds. The home of a service account in a container has none of them.
PERSONAL = r"/(?:Desktop|Documents|Downloads|Dropbox|Pictures|Movies|Music)\b"
#: A pull request, or an issue named with its repository: ``#12`` alone may be a match or a ticket of the product, so
#: it counts from three digits on and right beside the round only.
NUMBERED = r"(?:[\w-]*[a-z]#\d+|(?:PR|pull request) #?\d+|this (?:PR|pull request))"
ROUND = r"\bround[- ]?\d+\b"
REVIEW = r"(?:agent[- ])?review(?:er)?"
#: A severity a review gave. The bare words stay legal, because the programs of the merge gate use them as a term:
#: the place of the finding (a number, a commit, a change) or a parenthesis around it is what tells a story.
GRADE = r"\b" + REVIEW + r" (?-i:HIGH|MEDIUM)s?"
COMMIT = r"(?=[a-f]*\d)[0-9a-f]{7,40}\b"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"

CATEGORIES: dict[str, Category] = {
    "profanity": Category(
        _any(r"fuck|shit|crap|damn|wtf|asshole|stupid|idiot|moron"),
        (Rule(WORDS, _any(USED + r"(?:fuck\w*|(?:bull|horse)?shit(?:s|ty|show|storm|load)?|wtf|assholes?)\b")),
         Rule(NOTES, _any(USED + r"(?:crap(?:py)?|(?:god)?damn(?:it)?|stupid(?:ly|ity)?|idiots?|idiotic|"
                                 r"morons?|moronic)\b"))),
        "a swear word or an insult", "say what is wrong in plain words"),
    "chat quote": Category(
        _any(r"operator|founder"),
        (Rule(WORDS, _any(
            LEADER + CLAUSE + r"{0,60}?\b20\d\d-\d\d-\d\d\b" + CLAUSE + r"{0,100}?[:,(]" + TALK,
            LEADER + r" (?:ruling|directive)s?\b" + CLAUSE + r"{0,80}?[:,(]" + TALK,
            r"\b(?-i:(?:OPERATOR|FOUNDERS?)(?:'S)? (?:ORDER|DECISION|REQUEST|WORDS))\b" + CLAUSE + r"{0,80}?[:,(]"
            + TALK,
            LEADER + CLAUSE + r"{0,60}?\bverbatim\b" + CLAUSE + r"{0,20}?[:,(]" + SHORT_QUOTE,
            CONDITION + LEADER + " " + SPOKE + r"(?: that)?[:,]?" + QUOTE)),),
        "a person's chat words are quoted as the reason",
        "state the rule and why it holds; a date and a decision link may stay"),
    "session link": Category(
        _any(r"claude\.ai/|chatgpt\.com/|chat\.openai\.com/|session_01|claude|codex|grok"),
        (Rule(EVERYWHERE, _any(
            r"\bclaude\.ai/(?:code|chat|share)/[\w-]*\d[\w-]*",
            r"\b(?:chatgpt\.com|chat\.openai\.com)/(?:c|share)/[\w-]+",
            r"\bsession_01(?=\w*(?-i:[A-Z]))(?=\w*(?-i:[a-z]))[0-9A-Za-z]{16,}\b")),
         Rule(PROSE, _any(r"\b(?:claude|codex|grok)\b[^\n]{0,80}?\b(?:session|transcript)\b[^\n]{0,20}?\b"
                          r"(?!123e4567-|(\w)\1{7}-)" + UUID))),
        "a chat session nobody else can open", "link the issue, the pull request or a file of this repository"),
    "private path": Category(
        _any(r"/users/|/home/|/tmp/claude-|worktrees/|projects/-users"),
        (Rule(EVERYWHERE, _any(
            HOME + r"(?:[a-z][\w.-]*|[A-Z][\w.-]*" + PERSONAL + ")", START + r"/home/[A-Za-z][\w.-]*" + PERSONAL,
            r"/tmp/claude-\d+", r"projects/-Users-\w+",
            r"(?<!\.\.\./)\b(?:Claude|Codex|Grok)Worktrees/[\w.-]+/(?!\.)[\w.-]+\b(?![-.]*[<{$])", flags=0)),),
        "a path that exists on one person's machine only",
        "use a configured root, a path inside the repository or a placeholder such as $HOME"),
    "assistant as reason": Category(
        _any(r"claude|codex|grok|gemini|copilot|gpt-|opus|sonnet|haiku|fable"),
        (Rule(PROSE, _any(
            CONDITION + ASSISTANT + r" (?:recommended|advised|insisted)\b",
            r"\b(?:as|because) " + ASSISTANT
            + r" (?:said|says|suggest(?:s|ed)|recommends|proposed|wanted|prefer(?:s|red))\b",
            ASSISTANT + r"'s (?:advice|recommendation)\b",
            r"\b(?:as (?:suggested|recommended|advised|proposed) by|on the advice of) " + ASSISTANT + r"\b(?!\.md)")),),
        "an assistant or a model is given as the reason", "give the technical reason, or the measurement behind it"),
    "manual as reason": Category(
        _any(r"(?:claude|agents|codex|gemini|grok)\.md"),
        (Rule(NOTES, _any(
            r"(?:^|[(,;:.—-] ?)(?:per|because of|due to) " + RULES_OF + MANUAL,
            r"\b(?:required|sanctioned|mandated|forbidden|banned|demanded) by " + RULES_OF + MANUAL,
            MANUAL + r" (?:requires|forbids|demands|mandates|bans)\b", MANUAL + r",? (?:rule \d|§)",
            r"\((?:see )?" + MANUAL + r",? [\"“]")),),
        "an agent manual is cited as the reason", "state the constraint itself"),
    "review narration": Category(
        _any(r"round|review|this pr\b|this pull request"),
        (Rule(PROSE, _any(
            NUMBERED + r",? (?:review )?\(?" + ROUND, ROUND + r"(?: review)?,? (?:of|on) " + NUMBERED,
            r"#\d{3,} " + ROUND, ROUND + r"(?: review)? (?:of|on) #\d{3,}",
            r"\(" + REVIEW + r" " + ROUND + r"[^()]{0,40}\)", r"\(" + ROUND + r" review\b[^()]{0,40}\)",
            ROUND + r"(?: review)? (?:finding\b|(?-i:HIGH|MEDIUM)\b)",
            r"\b(?:found|flagged|caught|raised|fixed|added) (?:in|by|at|on|during) (?:the )?" + REVIEW + r" " + ROUND,
            r"(?:^|[.;(] ?)this (?:PR|pull request) (?:adds|fixes|makes|introduces|started from|ports)\b",
            GRADE + r",? (?:on|of|from|in) (?:this (?:PR|pull request|change|diff)\b|#\d{3,}|" + NUMBERED + "|"
            + COMMIT + ")",
            GRADE + r"[,:]? \(?(?:[\w-]*[a-z])?#\d{3,}",
            r"\(" + GRADE + r"(?=\)|:|,? (?:on|of|from|in|round)\b)")),),
        "the story of a pull request or its review rounds", "describe what the code does now and why"),
}
