"""Section ``ci``: the secrets box that ``.hstack.yaml`` declares (``ci_secrets_box``) is online and kept apart.

``scripts/check_ci_secrets_box.py`` keeps other jobs' ``runs-on`` off the box; it reads files and cannot see how the
runner was registered. This row reads the registered runners and FAILs when:

* no runner of the declared name is registered, or it is not online: the box's jobs queue, then expire;
* its labels are not exactly the declared ones: an extra label lets other jobs in, a missing one leaves its own out;
* another runner carries the box's label: it may take a job holding secrets, on a machine that also runs pull
  request code.

Only runners registered for this repository are listed: one registered for its organization is not seen.

NA without the block, and then nothing is read; the name in a comment or in a script's path is no block. UNKNOWN when
the block is malformed or the runners cannot be listed (the endpoint needs repository administration). Runner names and
labels are read, never a secret.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from check_platform.context import TTL_LIVE_SECONDS, Context, as_list, guarded
from check_platform.review_listeners import RUNNERS_JQ
from check_platform.rows import MeasureError, Row, Status

if TYPE_CHECKING:
    from ci_secrets_box import SecretsBox

SECTION: Final = "ci"
PLACE: Final = 60
ROW: Final = "ci_secrets_box"
BLOCK: Final = "ci_secrets_box"
#: The block's key as YAML may write it: bare, quoted, in a flow mapping, or after ``?`` with comments before its colon.
#: What else matches is settled by ``read``.
KEY: Final = re.compile(BLOCK + r"""["']?\s*(?:#[^\n]*\n\s*)*:""")
CONFIG_NAME: Final = ".hstack.yaml"
COMMAND: Final = "python3 scripts/ci_secrets_box.py show"
TARGET: Final = "the declared secrets box is online with exactly its labels, and no other runner carries its label"
PAGE: Final = 100
#: More runners than this many pages hold is no repository's fleet: the listing is refused, never cut short.
MAX_PAGES: Final = 10
Runner = dict[str, object]


def _declared(ctx: Context) -> SecretsBox | None:
    """The declaration; ``None`` without the block, decided without PyYAML or the scripts package."""
    path = ctx.repo_root / CONFIG_NAME
    if not path.exists() or not KEY.search(path.read_text(encoding="utf-8")):
        return None
    from ci_secrets_box import SecretsBoxError, read  # scripts/, only where the block stands

    try:
        return read(path)
    except SecretsBoxError as exc:
        raise MeasureError(COMMAND, str(exc)) from exc


def registered(ctx: Context) -> list[Runner]:
    """Every registered runner: one page proves that a runner is there, never that one is missing."""
    first = f"repos/{ctx.repo}/actions/runners?per_page={PAGE}"
    found: list[Runner] = []
    for page in range(1, MAX_PAGES + 1):
        path = first if page == 1 else f"{first}&page={page}"
        answer = ctx.gh.json(path, jq=RUNNERS_JQ, ttl=TTL_LIVE_SECONDS)
        if not isinstance(answer, dict):
            raise MeasureError(f"gh api {path}", f"expected an object with total and runners, got {answer!r}"[:300])
        rows, total = as_list(answer.get("runners"), "runner listing"), answer.get("total")
        found += rows
        if len(found) == total:
            return found
        if not rows:
            break
    raise MeasureError(f"gh api {first}", f"{len(found)} runner(s) read, not the total GitHub gives; what the "
                                          "others are is not known")


def carried(runner: Runner) -> set[str]:
    labels = runner.get("labels")
    return {str(label).casefold() for label in labels} if isinstance(labels, list) else set()


def problems(box: SecretsBox, runners: list[Runner]) -> list[tuple[str, str]]:
    """``(what is wrong, what to do now)`` for each defect of the box among the registered ``runners``."""
    named = [runner for runner in runners if str(runner.get("name")).casefold() == box.runner.casefold()]
    found: list[tuple[str, str]] = []
    if not named:
        found.append((f"no runner named {box.runner} is registered",
                      f"register it with exactly the labels {list(box.labels)}, or correct {BLOCK}.runner"))
    for runner in named:
        if runner.get("status") != "online":
            found.append((f"{box.runner} is {runner.get('status')}",
                          "bring its runner service back: its jobs queue, and GitHub drops them after 24 h"))
        if (have := carried(runner)) != box.folded:
            found.append((f"{box.runner} carries {sorted(have)}, not exactly {sorted(box.folded)}",
                          "give it exactly the declared labels: one more lets other jobs in"))
    others = sorted(str(runner.get("name")) for runner in runners
                    if runner not in named and box.label.casefold() in carried(runner))
    if others:
        found.append((f"{', '.join(others)} also carry {box.label!r}",
                      f"remove {box.label!r} from {', '.join(others)}: they can take a job that holds secrets"))
    return found


def _row(ctx: Context) -> Row:
    box = _declared(ctx)
    if box is None:
        return Row(ROW, SECTION, Status.NA, f"{CONFIG_NAME} declares no `{BLOCK}` block: nothing was read", TARGET)
    runners = registered(ctx)
    jobs = tuple(f"{workflow}:{job}" for workflow, job in sorted(box.jobs))
    found = problems(box, runners)
    if not found:
        value = f"{box.runner} online, labels {list(box.labels)}; {len(jobs)} job(s) routed to it"
        return Row(ROW, SECTION, Status.PASS, value, TARGET, jobs)
    return Row(ROW, SECTION, Status.FAIL, "; ".join(what for what, _do in found), TARGET, jobs,
               "; ".join(do for _what, do in found))


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx))
