#!/usr/bin/env python3
"""A per-call record of the gh calls the quota floor sees, and who spends the shared REST bucket (hstack#4183).

One account's REST core bucket is shared by every session and daemon that runs ``gh`` as that account. The floor
(``gh_quota_floor.py``, hstack#3982) keeps only the shared ``rate_limit`` reading, so on 2026-11-11, with the
bucket empty for the last half hour before each refill, nobody could say who was spending it.

``record`` appends one JSON line per call to an hourly file beside the floor's readings (``ledger-<UTC
YYYYMMDDHH>.jsonl``). ``python3 gh_quota_ledger.py report [--hours N]`` sums the last hours by caller. A caller is
named by ``HSTACK_GH_CALLER`` when set, else the launchd job (``XPC_SERVICE_NAME``), else what the parent runs.

What it sees: every call through ``.safety-hooks/gh-only/gh`` (the daemons' entry point, every class), plus the calls
the ``gh`` wrapper hands to the floor (every command that can send a request, of every class; hstack#6506). It cannot
see a caller running the real ``gh`` by path or talking to the API without ``gh``.
A paginated read is one line: ``requests`` holds how many it sent; without it the report counts ``PAGINATED_CALLS``.

What a line holds is an ALLOWLIST, so no caller-supplied text can reach it (operator, 2026-11-11, after four
#4186 review rounds each found a new spelling past a narrower check):
- the gh command words, from gh's own vocabulary (``run list``);
- for ``gh api``, its HTTP method, its endpoint as a path TEMPLATE in which only fixed GitHub REST words survive
  (``repos/{}/{}/actions/runs``), and whether it had a query, never the query (``gh_quota_argv.call_shape``; no
  ``-R`` repo, whose arity the parser cannot know for every command);
- whether it paginates, and on a ``bypass`` line why the ETag cache let it by (``bypass_cause``, a fixed word);
- the UTC time as text (``utc``), the session or agent id from ``SESSION_ENV`` when it has an id's shape (hstack#4872),
  and ``X-RateLimit-Remaining`` (``remaining``) whenever the wrapper saw the response headers (a cached-path GET);
- ``revalidated_304``, written only when true: GitHub answered the call's conditional request with a 304, which it
  does not count against the bucket (hstack#5153). It is kept apart from ``cache`` so a call that also found cache
  damage keeps that diagnosis;
- ``http_status``, the status a ``gh api --include`` read printed first (``gh_quota_status``, hstack#6796), so a 304
  to the caller's own conditional request reads free; such a line is written once the call ends;
- ``requests``, what a paginated read sent (``gh_quota_pages``), or ``requests_unread``: gh's log did not read;
- ``credential``: ``user``, ``app_installation`` or ``unknown`` (a call that can reach a host other than github.com),
  from the token's documented prefix only (``gh_quota_credential``, hstack#5526); a line without it reads ``unknown``;
- ``bucket``: whose quota it spent, by the name of that login's reading file beside this one (``login_tag``);
- of the calling process, the executable itself, or for an interpreter only the exact forms
  ``<interpreter> <existing file>`` (for Python also after switches that take no value, ``-u``, ``-I -B``) and
  ``python -m <module>`` (``script_of``), never a scan of its arguments. The calling process is the parent, or past a
  gh shim the first process that is no shim (``gh_quota_caller``, hstack#6796); for an inline Python, perl, node or
  ruby program it is the nearest ancestor that runs a script. ``via`` names the shim or the inline program passed.
Anything else reads ``(unrecognised)``, ``{}`` or ``(no script file)``. A header, a field, a body, any flag value,
any owner, repo, id or ref, any part of a query and any other argument are never written.
``HSTACK_GH_LEDGER=0`` turns the record off; files older than ``KEEP_HOURS`` go when a new hour's file starts.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gh_quota_argv import BYPASS_CAUSES, CREDENTIAL_CLASSES, call_shape  # noqa: E402 - the sibling file
from gh_quota_caller import (  # noqa: E402 - ditto
    NO_SCRIPT,
    inline_program,
    is_gh_layer,
    parent_words,
    past_gh_layers,
    script_behind,
    script_name,
)
from gh_quota_caller import interpreter as _interpreter  # noqa: E402 - ditto
from gh_quota_credential import credential_class, ledger_fields, login_tag  # noqa: E402 - ditto

KEEP_HOURS = 48
PAGINATED_CALLS = 2  # a paginated line without ``requests``, like the board's ``gh_callers.PAGINATED_CALLS``
CACHE_OUTCOMES = {"hit-304", "hit-floor", "miss", "bypass", "damaged", "store-error", "credential-unresolved",
                  "unavailable", "hit-porcelain", "shadow-same", "shadow-differ", "shadow-miss"}
CACHE_CAUSES = {"corrupt-json", "schema", "base64", "checksum", "permission", "oserror", "timeout",
                "exit-nonzero", "empty-credential", "execution", "oversize", "future-mtime", "import-error"}
MAX_FIELD_CHARS = 300
#: A line at most this long is one atomic O_APPEND write on every local filesystem (PIPE_BUF is 4096 on Linux).
MAX_LINE_BYTES = 3500
#: No leading word boundary: a token embedded after a word character (``prefix_ghp_...``) is still a token (round 4).
TOKEN_SHAPES = re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
#: A secret-named assignment (digits allowed in the name, ``API_KEY2``) hides EVERYTHING after its ``=``.
SECRET_ASSIGNMENT = re.compile(
    r"\b([A-Za-z0-9_]*(?:TOKEN|SECRET|PASS|KEY|AUTH|CREDENTIAL|PRIVATE|COOKIE|SESSION|SIGNATURE)[A-Za-z0-9_]*)=.*",
    re.IGNORECASE | re.DOTALL)
URL_CREDENTIALS = re.compile(r"(//)[^/@\s]+@")
#: gh's command groups and verbs: a word in that position that is not one of them (a positional argument, a typo)
#: is left out, so an argument can never pass for a command word.
GH_GROUPS = frozenset(
    "agent-task alias api attestation auth browse cache co codespace completion config copilot extension gist "
    "gpg-key issue label org pr preview project release repo ruleset run search secret ssh-key status variable "
    "workflow".split())
GH_VERBS = frozenset(
    "add archive cancel check checkout checks clone close comment create delete delete-asset develop diff disable "
    "download edit enable fork get import install item-list lint list lock login logout ls merge rename reopen rerun "
    "refresh remove review run set set-default setup-git status switch sync token transfer unarchive unlock unpin pin "
    "update upload upgrade verify view watch ready commits code issues prs repos".split())
HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})
#: The fixed words of GitHub REST paths. Any other segment is a value a caller supplied and is written as ``{}``.
REST_PATH_WORDS = frozenset(
    "access_tokens actions alerts app apps approve artifacts assets assignees attempts autolinks blobs branches "
    "cache caches cancel check-runs check-suites clones code code-scanning codeowners collaborators comments commits "
    "compare contents dependabot deployments disable dispatches downloads emails enable environments events files "
    "force-cancel forks generate-notes gists git gpg_keys graphql hooks installation installations issues jobs keys "
    "labels languages latest lock logs members merge merges milestones notifications orgs pages pending_deployments "
    "permissions protection pulls rate_limit reactions readme ref refs registration-token releases remove-token "
    "repos repositories requested_reviewers rerun rerun-failed-jobs reviews rules rulesets runners runs search "
    "secret-scanning secrets stargazers status statuses sub_issues subscribers tags tarball teams timeline timing "
    "topics traffic trees usage user users variables views vulnerability-alerts workflows zipball".split())
#: Words that group other route words and are never followed by a value; every other route word may be.
REST_NAMESPACES = frozenset({"actions", "git", "search", "user", "dependabot", "code-scanning", "secret-scanning"})
#: Leading words and how many values follow them (``repos/{owner}/{repo}``).
REST_PREFIX_VALUES = {"repos": 2, "orgs": 1, "users": 1, "enterprises": 1}
HIDDEN = "…"
#: Where a session or agent names itself, first match wins; only an id-shaped value is written (hstack#4872).
SESSION_ENV = ("HSTACK_GH_SESSION", "HSTACK_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_SESSION_ID")
SESSION_SHAPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,79}")


def session_field(env: Mapping[str, str]) -> str:
    """The first id-shaped value of ``SESSION_ENV``, else ``""``: a free-text value is never written."""
    for name in SESSION_ENV:
        value = env.get(name, "").strip()
        if value and SESSION_SHAPE.fullmatch(value) and not TOKEN_SHAPES.search(value):
            return value
    return ""


def scrub(text: str) -> str:
    """``text`` with token shapes, URL credentials and the whole value of a secret-named assignment hidden."""
    text = URL_CREDENTIALS.sub(rf"\g<1>{HIDDEN}@", TOKEN_SHAPES.sub(HIDDEN, text))
    return SECRET_ASSIGNMENT.sub(lambda match: f"{match.group(1)}={HIDDEN}", text)[:MAX_FIELD_CHARS]


def command_field(command: str) -> str:
    """The gh group and verb from gh's own vocabulary (``run list``); a word outside it is never written."""
    group, _, verb = command.partition(" ")
    if group not in GH_GROUPS:
        return "(unrecognised)"
    return f"{group} {verb}" if verb in GH_VERBS else group


def method_field(method: str) -> str:
    """An HTTP verb, else ``(other)``: the value of ``-X`` is free text."""
    return method if method in HTTP_METHODS else ("" if not method else "(other)")


def endpoint_field(endpoint: str) -> str:
    """The API path as a ROUTE TEMPLATE of the form ``<prefix>/<namespace>*/<collection>/{}`` (operator, 2026-11-11).

    The prefix is ``repos/{}/{}``, ``orgs/{}``, ``users/{}`` or ``enterprises/{}``. Then come namespace words, which
    a fixed word always follows (``actions``, ``git``, ``search``, ``user``), then at most ONE collection word. The
    first segment after a collection, or any unknown segment, ends the template as a single ``{}``: whatever
    follows a value is never read, since its role cannot be known without a full route table (round 5 found an owner
    spelled ``actions``, round 6 a tag spelled ``keys``). So ``repos/o/r/actions/runs`` reads
    ``repos/{}/{}/actions/runs`` and ``repos/o/r/releases/tags/keys`` reads ``repos/{}/{}/releases/{}``. No query
    either, not even a name: a bare ``?<token>`` is all name (round 3)."""
    path = endpoint.partition("?")[0].partition("#")[0]
    if "://" in path:
        path = path.partition("://")[2].partition("/")[2]
    segments = [segment for segment in path.split("/") if segment]
    if segments[:2] == ["api", "v3"]:
        segments = segments[2:]
    lead = REST_PREFIX_VALUES.get(segments[0], 0) if segments else 0
    template = [segments[0], *["{}"] * min(lead, len(segments) - 1)] if lead else []
    for segment in segments[len(template):]:
        if segment not in REST_PATH_WORDS:
            return "/".join([*template, "{}"])
        template.append(segment)
        if segment not in REST_NAMESPACES:
            return "/".join([*template, "{}"] if len(segments) > len(template) else template)
    return "/".join(template)


def query_present(endpoint: str) -> bool:
    """Whether the endpoint carried a query string (its content is never written)."""
    return bool(endpoint.partition("?")[2])


def script_of(words: Sequence[str]) -> str:
    """What the parent runs (``script_name``), scrubbed; a file by its full path, so all calls of one script add up."""
    name = script_name(words)
    return scrub(os.path.abspath(name) if os.path.isfile(name) else name)


def parent_script(pid: int) -> tuple[str, str]:
    """``(script_of`` the caller, the label of the nearest gh shim passed or ``"")``: the caller is ``pid``, or past a
    gh shim the first process that is none; an inline program (``inline_program``) gives its place to the script it
    runs in, and is the label when no shim was passed. A failed read is said on stderr and recorded as
    ``unattributed (<why>)``."""
    def is_layer(seen: Sequence[str]) -> bool:
        return is_gh_layer(seen, GH_GROUPS, GH_VERBS, _interpreter)

    try:
        words, layer = past_gh_layers(pid, parent_words, is_layer)
        script, via = script_of(words), caller_label({}, script_of(layer)) if layer else ""
        if script.endswith(NO_SCRIPT) and inline_program(words):
            owner = script_behind(pid, parent_words, is_layer)
            if owner:
                return script_of(owner), via or script
        return script, via
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"hstack/gh: call ledger could not read parent process {pid} ({type(exc).__name__}: {exc}); "
              "recording the call as unattributed", file=sys.stderr)
        return f"unattributed ({type(exc).__name__}: {str(exc)[:120]})", ""


def caller_label(env: Mapping[str, str], script: str) -> str:
    """``HSTACK_GH_CALLER``, else the launchd job, else the base name of what the parent runs."""
    declared = env.get("HSTACK_GH_CALLER", "").strip()
    if declared:
        return declared[:80]
    service = env.get("XPC_SERVICE_NAME", "").strip()
    if service and service != "0" and not service.startswith("application."):
        return service[:80]
    if script.endswith(")") or " -m " in script:
        return script[:80]
    return Path(script).name[:80]


def ledger_path(root: Path, now: float) -> Path:
    """The hourly file a call made at ``now`` belongs to (UTC hours, so a clock change never merges two hours)."""
    return root / f"ledger-{time.strftime('%Y%m%d%H', time.gmtime(now))}.jsonl"


def entry_line(argv: Sequence[str], *, klass: str, rest_read: bool, refused: bool, env: Mapping[str, str],
               now: float, parent: str, cache: str = "bypass", cache_cause: str = "", bypass_cause: str = "",
               cache_log_error: str = "", remaining: int | None = None, revalidated_304: bool = False, via: str = "",
               credential: str = "unknown", http_status: int | None = None, stopped_mid_run: bool = False,
               requests: int | None = None, bucket: str = "") -> bytes:
    """One call as one JSON line of allowlisted fields; each free field is capped, so the line stays atomic."""
    shape = call_shape(argv)
    entry: dict[str, object] = {
        "t": round(now, 3), "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "session": session_field(env), "class": klass, "rest_read": rest_read, "refused": refused,
        "cache": cache if cache in CACHE_OUTCOMES else "bypass",
        "paginated": "--paginate" in argv, "caller": caller_label(env, parent), "parent": parent,
        "command": command_field(shape["command"]), "method": method_field(shape["method"]),
        "endpoint": endpoint_field(shape["endpoint"]), "query": query_present(shape["endpoint"]),
        **ledger_fields(credential, bucket),
    }
    if isinstance(remaining, int) and not isinstance(remaining, bool) and remaining >= 0:
        entry["remaining"] = remaining
    # A read stopped mid-run was sent, then the floor stopped it: not `refused`, which never reached GitHub.
    flags = {"revalidated_304": revalidated_304, "stopped_mid_run": stopped_mid_run, "requests_unread": requests == 0}
    entry.update({name: True for name, on in flags.items() if on})
    entry.update({name: value for name, value in (("requests", requests), ("via", via[:MAX_FIELD_CHARS])) if value})
    if isinstance(http_status, int) and not isinstance(http_status, bool) and 100 <= http_status <= 599:
        entry["http_status"] = http_status
    allowlisted = (("cache_cause", cache_cause, CACHE_CAUSES), ("cache_log_error", cache_log_error, CACHE_CAUSES),
                   ("bypass_cause", bypass_cause if cache == "bypass" else "", BYPASS_CAUSES))
    entry.update({name: value for name, value, allowed in allowlisted if value in allowed})
    line = (json.dumps(entry, ensure_ascii=False) + "\n").encode()
    if len(line) > MAX_LINE_BYTES:
        raise ValueError(f"call ledger line is {len(line)} bytes, over {MAX_LINE_BYTES}")
    return line


def record(argv: Sequence[str], *, klass: str, rest_read: bool, refused: bool, root: Path,
           env: Mapping[str, str], now: float | None = None, parent_pid: int | None = None, cache: str = "bypass",
           cache_cause: str = "", cache_log_error: str = "", remaining: int | None = None, bypass_cause: str = "",
           revalidated_304: bool = False, real_gh: str = "", http_status: int | None = None,
           stopped_mid_run: bool = False, caller: tuple[str, str] | None = None, requests: int | None = None) -> None:
    """Append one call to its hourly file in one O_APPEND write; ``real_gh`` answers ``credential_class``.

    ``caller`` is :func:`parent_script`'s answer when the caller has it already: that function starts a process,
    which a program that records call after call cannot pay each time."""
    if env.get("HSTACK_GH_LEDGER", "").strip() == "0":
        return
    now = time.time() if now is None else now
    parent, via = caller or parent_script(os.getppid() if parent_pid is None else parent_pid)
    line = entry_line(argv, klass=klass, rest_read=rest_read, refused=refused, env=env, now=now, parent=parent,
                      cache=cache, cache_cause=cache_cause, cache_log_error=cache_log_error, remaining=remaining,
                      revalidated_304=revalidated_304, credential=credential_class(real_gh, env, argv, root),
                      bypass_cause=bypass_cause, via=via, http_status=http_status, stopped_mid_run=stopped_mid_run,
                      requests=requests, bucket=login_tag(env, argv))
    path = ledger_path(root, now)
    fresh = not path.exists()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        written = os.write(handle, line)
    finally:
        os.close(handle)
    if written != len(line):  # a full disk; finishing it with a second write could interleave with another caller
        raise OSError(f"call ledger {path}: wrote {written} of {len(line)} bytes, so its last line is truncated "
                      "and `report` will name it as damaged")
    if fresh:
        prune(root, now)


def prune(root: Path, now: float) -> None:
    """Remove the hourly files last written more than ``KEEP_HOURS`` before ``now``."""
    cutoff = now - KEEP_HOURS * 3600
    for old in root.glob("ledger-*.jsonl"):
        if old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)


def load(root: Path, since: float) -> tuple[list[dict[str, object]], list[str]]:
    """Every recorded call at or after ``since``, and one ``<file>:<line>: <cause>`` per line that is not a call.

    Appends are atomic, so a damaged line is real corruption: ``main`` reports it and exits 1, so the totals are
    never read as complete (#4186 review round 5).
    """
    rows: list[dict[str, object]] = []
    damaged: list[str] = []
    for path in sorted(root.glob("ledger-*.jsonl")):
        if path.stat().st_mtime < since:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            try:
                row = json.loads(line)
            except ValueError as exc:
                damaged.append(f"{path}:{number}: not JSON ({exc})")
                continue
            if not isinstance(row, dict) or not isinstance(row.get("t"), (int, float)):
                damaged.append(f"{path}:{number}: not a call record (no numeric 't')")
            elif row.get("credential", "unknown") not in CREDENTIAL_CLASSES:  # never printed: it could be a token
                damaged.append(f"{path}:{number}: credential outside {', '.join(CREDENTIAL_CLASSES)}")
            elif float(row["t"]) >= since:
                rows.append(row)
    return rows, damaged


def requests_of(row: Mapping[str, object]) -> int:
    """The requests one line stands for: its counted ``requests``, else the stated weight of a paginated read."""
    return int(str(row.get("requests") or (PAGINATED_CALLS if row.get("paginated") else 1)))


def summarise(rows: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Per (caller, class, credential): REST requests, of which lines paginated, refused calls, other calls; most
    requests first. A line written before hstack#5526 has no credential and reads ``unknown``, never ``user``."""
    totals: dict[tuple[str, str, str], dict[str, int]] = {}
    for row in rows:
        key = (str(row.get("caller", "?")), str(row.get("class", "?")), str(row.get("credential", "unknown")))
        counts = totals.setdefault(key, {"rest_reads": 0, "paginated": 0, "refused": 0, "other": 0})
        if row.get("refused"):
            counts["refused"] += 1
        elif row.get("rest_read"):
            counts["rest_reads"] += requests_of(row)
            counts["paginated"] += 1 if row.get("paginated") else 0
        else:
            counts["other"] += 1
    table = [{"caller": caller, "class": klass, "credential": credential, **counts}
             for (caller, klass, credential), counts in totals.items()]
    return sorted(table, key=lambda item: (-int(str(item["rest_reads"])), str(item["caller"])))


def render(table: Sequence[Mapping[str, object]], hours: float, root: Path) -> str:
    """The summary as a fixed-width table, REST reads also per hour."""
    lines = [f"gh calls recorded in {root} over the last {hours:g} h (a paginated read counts its pages, "
             f"{PAGINATED_CALLS} when they were not counted)",
             f"{'caller':<44} {'class':<9} {'credential':<16} {'REST reads':>10} {'/h':>7} {'paginated':>9} "
             f"{'refused':>7} {'other':>6}"]
    for row in table:
        reads = int(str(row["rest_reads"]))
        lines.append(f"{str(row['caller'])[:44]:<44} {str(row['class']):<9} {str(row.get('credential')):<16} "
                     f"{reads:>10} {reads / hours:>7.0f} {row['paginated']!s:>9} {row['refused']!s:>7} "
                     f"{row['other']!s:>6}")
    if not table:
        lines.append("(no call recorded in this window)")
    return "\n".join(lines)


def default_root(env: Mapping[str, str]) -> Path:
    """The floor's own reading directory, so the ledger sits beside the readings it explains."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from gh_quota_floor import quota_root

    return quota_root(env)


def main(argv: Sequence[str]) -> int:
    """``report [--hours N] [--dir DIR] [--json]``: who made the recorded gh calls; 1 when a ledger line is damaged
    (the totals are then incomplete), 2 on a usage error."""
    import argparse

    parser = argparse.ArgumentParser(prog="gh_quota_ledger.py")
    sub = parser.add_subparsers(dest="command", required=True)
    report = sub.add_parser("report", help="sum the recorded calls by caller and class")
    report.add_argument("--hours", type=float, default=1.0)
    report.add_argument("--dir", type=Path, default=None)
    report.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv))
    if args.hours <= 0:
        parser.error(f"--hours must be positive, got {args.hours}")
    root = args.dir or default_root(os.environ)
    rows, damaged = load(root, time.time() - args.hours * 3600)
    table = summarise(rows)
    print(json.dumps(table, indent=2) if args.json else render(table, args.hours, root))
    for problem in damaged:
        print(f"gh_quota_ledger: {problem}", file=sys.stderr)
    if damaged:
        print(f"gh_quota_ledger: {len(damaged)} damaged line(s): the totals above are INCOMPLETE", file=sys.stderr)
    return 1 if damaged else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
