"""What the ask-first rules read about production (``ask_first_checks.py``, ``ask_first_report.py``; founders'
decision, 2026-12-23, hstack#7339): rows changed by hand in a production database, which ask, and a program stopped or
restarted by hand on a production server, which runs and is told after it.

Which servers and databases are production is the repository's own setting (``agent_hooks.ask_first.production``).
Empty, nothing here matches. A script file that the command names is not opened: a deploy script does both by design.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatchcase

from ask_first_shell import CONTAINER, HERE, Line, Run, inputs, ssh_host, ssh_options
from ask_first_table import Production

SQL_CLIENT = frozenset({"psql", "mysql", "mariadb", "cockroach", "clickhouse-client"})
# Text a client reads from another command: printed and piped into it, or a here-string. Printed text that goes
# elsewhere is no SQL, even beside a client.
_CLIENT_NAME = r"(?<![\w.-])(?:psql|mysql|mariadb|cockroach|clickhouse-client)(?![\w.-])"
_TO_CLIENT = re.compile(
    r"\b(?:echo|printf)\b((?:\"[^\"]*\"|'[^']*'|[^;&|\"'\n])*)(?:\|(?!\|)[^|;&\n]*)*?\|(?!\|)[^|;&\n]*?" + _CLIENT_NAME
    + "|" + _CLIENT_NAME + r"[^;&|\n]*?<<<\s*(\"[^\"]*\"|'[^']*'|[^\s;&|]+)")
_READS_SQL = re.compile(r"(?<![\w.-])(?:psql|mysql|mariadb|bash|sh)(?![\w.-])")
_INTERPRETER = re.compile(r"python[\d.]*|node|ruby|perl")
_EXPLAINED = re.compile(r"\bexplain\s+(?!\(?\s*analy[sz]e)[^;]*", re.IGNORECASE)
_NOT_KEPT = r"(?!(?:pg_temp|temp|tmp)_?)"  # a scratch table, as for DROP
_WRITE = re.compile(
    rf"\b(?:(update)\s+(?:only\s+)?(?!set\b){_NOT_KEPT}([\w.\"$-]+)\s+(?:as\s+)?(?:(?!set\b)\w+\s+)?set\s|"
    rf"(delete)\s+from\s+(?:only\s+)?{_NOT_KEPT}([\w.\"$-]+)|"
    rf"(truncate)\s+(?:table\s+)?(?:only\s+)?{_NOT_KEPT}([\w.\"$-]+)\s*(?:;|,|$|[\"']|cascade\b|restart\b))",
    re.IGNORECASE)
_LOOP = re.compile(r"\bfor\s+([A-Za-z_]\w*)\s+in\s+([^;\n]+)")
_LOOP_VALUE = re.compile(r"\$\{?=?([A-Za-z_]\w*)\}?")

_VERBS = frozenset({"stop", "restart", "try-restart", "reload-or-restart", "condrestart", "kill"})
_SYSTEM_DOWN = frozenset({"reboot", "poweroff", "halt", "shutdown"})
_WITH_VALUE = frozenset({"-s", "--signal", "-t", "--time", "--timeout", "-p", "--project-name", "--project-directory",
                         "--profile", "--env-file", "--file", "-H", "--host", "-c", "--context", "-u", "-U", "-n",
                         "--job-mode", "-M", "--machine"})
_NO_STOP = re.compile(r"-(?:0|l|L|HUP|SIGHUP|USR[12]|SIGUSR[12]|1)")  # asks for nothing, or for a reload
_PLAIN_NAME = re.compile(r"[\w@.:-]+")
_ONE_HOST = re.compile(r"[\w\[][\w.@:\[\]%/-]*")
_SSH_LOGIN = "iplFJo"  # the options the connection needs; a port forward is not one
# A client given its statement in its words reads no input: `psql -Atc "SELECT 1"`, `mysql -e "SELECT 1"`.
_OWN_STATEMENT = {"psql": re.compile(r"-[aAbeEHnqsStwWxXz01]*c.*|--command(=.*)?", re.DOTALL),
                  "mysql": re.compile(r"-[ABbCEfGHiNnqrstvX]*e.*|--execute(=.*)?", re.DOTALL)}
_OWN_STATEMENT["mariadb"] = _OWN_STATEMENT["mysql"]
# Unless a word may name the input as well: `-f -`, `-f-`, `--file=-`, `/dev/stdin`, `/dev/fd/0`, a variable.
_MAY_NAME_INPUT = re.compile(r"-(?=\s|$)|stdin|/fd/|[$`]", re.IGNORECASE)
# The quotes of a PostgreSQL text, `$$ok$$` or `$tag$ok$tag$`, are no variable; what stands between them is still read.
_DOLLAR_QUOTED = re.compile(r"(\$(?:[A-Za-z_]\w*)?\$)(.*?)\1", re.DOTALL)


@dataclass(frozen=True)
class Stop:
    """One program stopped or restarted by hand on a production server."""

    program: str
    #: The one computer it ran on, as the command names it, without the user; never the pattern of the setting.
    server: str
    restarted: bool
    #: The read-only command that says whether it is up again, ``""`` when none can.
    state: str = ""
    #: The options and the host of the ``ssh`` command that stopped it, none when the call does not say them.
    login: tuple[str, ...] = ()


def each_host(host: str, line: Line) -> list[str]:
    """The computers ``host`` stands for: itself, or each value of the loop that names it (``for h in a b``)."""
    named = _LOOP_VALUE.search(host)
    values = [value for name, given in _LOOP.findall(line.command) if named and name == named[1]
              for value in given.split()]
    if named is None or not values:
        return [host]
    return [host.replace(named[0], value.strip("\"'")) for value in values]


def without_user(host: str) -> str:
    """The computer alone, of the ways ``ssh`` takes it: ``name``, ``user@name``, ``ssh://user@name``."""
    return host.rpartition("@")[2].removeprefix("ssh://")


def production_servers(run: Run, line: Line, production: Production) -> list[str]:
    """Every production server the command runs on, by its own name."""
    if run.place == HERE or not run.host:
        return []
    patterns = [without_user(server).lower() for server in production.servers]
    return [host for host in map(without_user, each_host(run.host, line))
            if any(fnmatchcase(host.lower(), pattern) for pattern in patterns)]


def _login(run: Run, server: str, line: Line) -> tuple[str, ...]:
    """What ``ssh`` needs to reach ``server`` the way ``run`` did, ``()`` when the call's text does not say it."""
    if not run.ssh:
        return ()
    host = next((one for one in each_host(ssh_host(run.ssh), line) if without_user(one) == server), "")
    kept = [word for letter, value in ssh_options(run.ssh)[0] if letter in _SSH_LOGIN for word in (f"-{letter}", value)]
    known = _ONE_HOST.fullmatch(host) and not any("$" in word for word in kept)
    return (*kept, host) if known else ()


def sql_said(line: Line) -> list[str]:
    """The SQL a client of the call is given: in its words, by a pipe, a here-string or a heredoc."""
    said = [run.text for run in line.runs if run.words[0] in SQL_CLIENT]
    said += [piped or given for piped, given in _TO_CLIENT.findall(line.command)]
    return said + [body for head, body, _folder in line.fed if _READS_SQL.search(_opener(head))]


def _opener(head: str) -> str:
    """The pipeline that opens the heredoc of a line, without the commands before and after it."""
    before, _mark, after = head.partition("<<")
    if "<<" in after:
        return head
    return re.split(r";|&&|\|\|", before)[-1] + " " + re.split(r";|&&|\|\|", after)[0]


def rows_written(line: Line, production: Production, notes: list[str]) -> str:
    """The production table whose rows the call changes or deletes: only what a production client is given counts.
    ``notes`` gets what could not be read."""
    said = [run.text for run in line.runs if _is_live(run, line, production)]
    if not said:
        return ""
    said += [text for text, readers in inputs(line, notes)
             if any(_is_live(run, line, production) and _reads_input(run, readers) for run in readers)]
    found = next(filter(None, (_WRITE.search(_EXPLAINED.sub("", text)) for text in said)), None)
    if found is None:
        return ""
    verb, table = next((found[at], found[at + 1]) for at in (1, 3, 5) if found[at])
    return f"{verb.lower()} on the table {table}"


def _reads_input(run: Run, readers: tuple[Run, ...]) -> bool:
    """Whether the command may read what is piped or fed to it: every one but a client that has its statement in its own
    words and nothing in them that can stand for its input. Behind ``xargs`` the input becomes its words."""
    own = _OWN_STATEMENT.get(run.words[0])
    if own is None or any(one.words[0] == "xargs" for one in readers):
        return True
    words = [_DOLLAR_QUOTED.sub(r"\2", word) if run.words[0] == "psql" else word for word in run.words[1:]]
    if any(map(_MAY_NAME_INPUT.search, words)):
        return True
    return not any(own.fullmatch(word) for word in run.words[1:])


def _is_live(run: Run, line: Line, production: Production) -> bool:
    """Whether the command is a client of a production database, or a program text given on a production server."""
    program = run.words[0]
    if program in SQL_CLIENT and {name.lower() for name in production.databases} & _databases(run):
        return True
    client = program in SQL_CLIENT | {"sqlite3"} or _INTERPRETER.fullmatch(program) is not None
    return client and bool(production_servers(run, line, production))


def _databases(run: Run) -> set[str]:
    """The names in a client's words, its SQL left out: a database, a server, the parts of an address."""
    words = [word for word in run.words[1:] if not re.search(r"\s", word) or "dbname=" in word or "host=" in word]
    return {part.lower() for word in words for part in re.split(r"[\s/@:=?&,;]+", re.sub(r"^-[dh](?=\w)", "", word))}


def stops(line: Line, production: Production) -> list[Stop]:
    """Every program the call stops or restarts, once for each production server it does it on."""
    if not production.servers:
        return []
    found = []
    for run in line.runs:
        if stopped := _stopped(run):
            state = "" if run.place == CONTAINER else stopped[2]  # the server itself does not know that program
            found += [Stop(stopped[0], server, stopped[1], state, _login(run, server, line))
                      for server in production_servers(run, line, production)]
    return list(dict.fromkeys(found))


def _plain(words: tuple[str, ...], with_value: frozenset[str] = _WITH_VALUE) -> list[str]:
    """The words that are no option and no option's value."""
    kept, skip = [], False
    for word in words[1:]:
        if skip or word[:1] == "-":
            skip = not skip and word in with_value
            continue
        kept.append(word)
    return kept


def _stopped(run: Run) -> tuple[str, bool, str] | None:
    """``(program, whether it is started again, the command that reads its state)``."""
    program, words = run.words[0], _plain(run.words)
    if program in _SYSTEM_DOWN or program == "systemctl" and words[:1] and words[0] in _SYSTEM_DOWN:
        return "the whole server", "reboot" in run.words, ""
    if program in ("kill", "pkill", "killall"):
        if any(_NO_STOP.fullmatch(word) for word in run.words[1:]) or not words:
            return None
        return f"process {' '.join(words)}", False, ""
    if program == "service" and len(words) > 1 and words[1] in _VERBS:
        return words[0], words[1] != "stop", _state("systemctl is-active", words[:1])
    if program in ("docker", "podman", "docker-compose"):
        return _container_stopped(run, words)
    if program in ("systemctl", "supervisorctl", "pm2", "kubectl") and words:
        words = words[1:] if program == "kubectl" and words[0] == "rollout" else words
        if words and words[0] in (_VERBS if program != "kubectl" else {"restart"}):
            user = " --user" if "--user" in run.words else ""
            read = {"systemctl": f"systemctl{user} is-active", "supervisorctl": "supervisorctl status"}.get(program, "")
            return " ".join(words[1:]) or program, "restart" in words[0], _state(read, words[1:])
    return None


def _container_stopped(run: Run, words: list[str]) -> tuple[str, bool, str] | None:
    compose = run.words[0] == "docker-compose" or words[:1] == ["compose"]
    if compose:
        words = _plain(run.words, _WITH_VALUE | {"-f"})
    words = words[1:] if words[:1] in (["compose"], ["container"]) else words
    verb, names = "".join(words[:1]), words[1:]
    if compose:
        again = verb == "restart" or verb == "up" and "--force-recreate" in run.words
        if not again and verb not in ("stop", "down", "kill"):
            return None
        return " ".join(names) or f"the containers of {run.cwd}", again, ""
    forced = verb == "rm" and any(re.fullmatch(r"-\w*f\w*|--force", word) for word in run.words)
    if verb not in ("stop", "restart", "kill") and not forced or not names:
        return None
    # The program that stopped it: podman does not know docker's containers, nor docker podman's.
    return " ".join(names), verb == "restart", _state(f"{run.words[0]} inspect -f '{{{{.State.Status}}}}'", names)


def _state(read: str, names: list[str]) -> str:
    """The reading command for these names; none when a name is no plain word, since a shell will read it."""
    plain = bool(names) and all(map(_PLAIN_NAME.fullmatch, names))
    return f"{read} {' '.join(names)}" if read and plain else ""
