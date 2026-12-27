#!/usr/bin/env python3
"""GitHub's call limit during one Agent Review: wait for the reset, or say that the review did not run.

``agent-review-call-limit.sh`` puts a ``gh`` first on the PATH of ``agent-review.sh``, so every ``gh`` call of a review,
its Python readers' included, comes here first. What counts as a refusal for the limit is in
``agent_review_call_limit_rules.py``; a 403 for missing rights is none and is passed on at once.

* A refused READ runs again at the reset named in the headers of one real call (``gh api rate_limit`` can show room
  while real calls are refused).
* The verdict comment and the commit status are sent at most twice, the second time only after a refusal. What was
  checked before a wait may be old after it, so :func:`look_again` checks it again before the write. An unclear answer
  (a 5xx, a timeout) is passed on, because such a write may have landed, and so is every other write.
* While the reviewers run nothing waits: a review slot or a lock is held (``$AGENT_REVIEW_CALL_LIMIT_UNTIL`` is 0).
* A wait past the review's bound, or past that time, is not begun: the call fails, no later call is sent, no reviewer
  starts and no verdict is published. :meth:`State.ending` keeps the reason, a limit that still holds or a verdict that
  could not be confirmed after a wait, and :func:`finish` says it on the pull request.

The waits go to ``log`` in ``$AGENT_REVIEW_CALL_LIMIT_STATE``: some readers take any text on stderr for a failure.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gh_backoff  # noqa: E402
from agent_review_call_limit_rules import (  # noqa: E402
    NEW_HEAD,
    OVERRULED,
    OWN_CALL_SECONDS,
    RESET_MARGIN_SECONDS,
    STANDS,
    UNNAMED_WAIT_SECONDS,
    Answer,
    Ending,
    Gh,
    Withheld,
    blocked_meanwhile,
    cause,
    comment_body,
    comments_since,
    is_comment,
    is_overruled,
    is_there,
    judged_of,
    limited,
    paris,
    probe_args,
    read_limit,
    rows_of,
    status_sha,
)

STATE_ENV = "AGENT_REVIEW_CALL_LIMIT_STATE"
UNTIL_ENV = "AGENT_REVIEW_CALL_LIMIT_UNTIL"
MAX_WAIT_ENV = "AGENT_REVIEW_GITHUB_LIMIT_WAIT_SECONDS"
#: The most seconds ONE try of a call may run, set by a caller whose own time limit leaves room for the waits.
TRY_ENV = "AGENT_REVIEW_GH_TRY_SECONDS"


class State:
    """The folder the ``gh`` calls of one review share: the waits, the refusals still open, and what was published."""

    def __init__(self, folder: Path, max_wait: float, until: float) -> None:
        self.folder, self.max_wait, self.until = folder, max_wait, until

    def append(self, name: str, line: str) -> None:
        with (self.folder / name).open("a", encoding="utf-8") as file:
            file.write(line + "\n")

    def say(self, text: str) -> None:
        self.append("log", f"{paris(time.time())}: {text}")

    def waits(self) -> list[float]:
        """The seconds of each wait this review began."""
        waits = self.folder / "waits"
        return list(map(float, waits.read_text(encoding="utf-8").split())) if waits.exists() else []

    def waited_since(self, path: Path) -> bool:
        """Whether a wait began after ``path`` was written; the same moment counts as after."""
        waits = self.folder / "waits"
        return waits.exists() and waits.stat().st_mtime_ns >= path.stat().st_mtime_ns

    def budget(self, now: float) -> float:
        """The seconds this review may still wait from ``now``."""
        return min(self.max_wait - sum(self.waits()), self.until - now)

    def open_refusal(self) -> Path:
        """A new file for one refused call; it stays when its process is killed during the wait."""
        handle, name = tempfile.mkstemp(prefix="refused-", dir=self.folder)
        os.close(handle)
        return Path(name)

    def refusals(self) -> list[float]:
        """When each call that is still unanswered could run again; without a named reset, GitHub's wait from now."""
        texts = [path.read_text(encoding="utf-8").strip() for path in sorted(self.folder.glob("refused-*"))]
        return [float(text) if text else time.time() + UNNAMED_WAIT_SECONDS for text in texts]

    def give_up(self, text: str) -> None:
        """From here no call of the review is sent (:func:`run_call`)."""
        (self.folder / "gave-up").touch()
        self.say(text)

    def withhold(self, why: Withheld, mark: Path | None) -> None:
        """Keep why a verdict is not sent after a wait. ``mark``, the refusal that was waited for, is over; another open
        one is a check that was refused itself: then the limit is the reason, and that file has its reset."""
        if all(mark is not None and path.name == mark.name for path in self.folder.glob("refused-*")):
            part = self.folder / "withheld.part"  # renamed, so that finish never reads half of it
            part.write_text(json.dumps([str(why), why.then]), encoding="utf-8")
            part.replace(self.folder / "withheld")
            if mark is not None:
                mark.unlink()
        self.give_up(f"the verdict is not sent after a wait: {why}")

    def ending(self) -> Ending | None:
        """Why this review ends without its verdict; ``None`` when neither a refusal nor a check after one says so."""
        withheld = self.folder / "withheld"
        if withheld.exists():
            reason, then = json.loads(withheld.read_text(encoding="utf-8"))
            return Ending(f"the verdict was not published after a wait for GitHub's call limit: {reason}", then)
        refusals = self.refusals()
        if not refusals:
            return None
        lacks = "the verdict was not published" if (self.folder / "reviewed").exists() else "not reviewed"
        until = max(refusals)
        return Ending(f"{lacks}: GitHub's call limit, resets at {paris(until)}", until=until)


@dataclass(frozen=True)
class Review:
    """What every call of one review needs."""

    gh: Gh
    state: State
    repo: str
    since: float
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep


def name_reset(review: Review, args: Sequence[str], err: bytes, mark: Path, tries: int) -> tuple[float, str]:
    """The seconds until the refused call can run again, kept in ``mark`` as a time, and what the probe said."""
    mark.write_text("", encoding="utf-8")  # a reset from before is over: while the probe runs, none is known
    ready_at, said = read_limit(review.gh, probe_args(args, err, review.repo), review.clock)
    now = review.clock()
    # When the probe found room, the call runs at once, one time; refused again, it waits as when no reset is named.
    wait = max(ready_at - now, RESET_MARGIN_SECONDS) if ready_at > now else 0 if tries == 1 else UNNAMED_WAIT_SECONDS
    mark.write_text(f"{now + wait:.0f}\n", encoding="utf-8")
    return wait, said


def wait_for_reset(review: Review, args: Sequence[str], err: bytes, mark: Path, tries: int) -> bool:
    """Wait until the refused call can run again; False, with nothing waited, when that does not fit the time left."""
    state, call = review.state, f"gh {' '.join(args[:3])}"
    wait, said = name_reset(review, args, err, mark, tries)
    now = review.clock()
    left = state.budget(now)
    if wait > left:
        state.give_up(f"{call} refused until {paris(now + wait)}, longer than the {max(left, 0):.0f} s this review "
                      f"may still wait, so it stops here ({said})")
        return False
    state.say(f"{call} refused, trying again in {wait:.0f} s ({said})")
    state.append("waits", f"{wait:.0f}")
    review.sleep(wait)
    return True


def run_read(review: Review, args: Sequence[str], seconds: float | None) -> Answer:
    """One read, run again after each refusal for the limit while the review may wait."""
    mark: Path | None = None
    tries = 0
    while True:
        answer = review.gh(args, None, seconds)
        if not limited(args, answer):
            if mark is not None:
                mark.unlink()
            return answer
        tries += 1
        mark = mark or review.state.open_refusal()
        if not wait_for_reset(review, args, answer.err, mark, tries):
            return Answer(answer.code or 1, answer.out, answer.err)


def effect_there(review: Review, args: Sequence[str]) -> bool:
    """Whether what ``args`` writes is on GitHub already; :class:`Withheld` when that cannot be read, or another review
    decided against it."""
    sha, what = status_sha(args), "comments" if is_comment(args) else "commit statuses"
    lookup = comments_since(review.repo, args[2], review.since)
    if sha is not None:
        lookup[2] = f"repos/{review.repo}/commits/{sha}/statuses?per_page=100"
    answer = run_read(review, lookup, OWN_CALL_SECONDS)
    if answer.code != 0:
        review.state.say(f"the lookup of {lookup[2]} {cause(answer)}")
        raise Withheld(f"the {what} could not be read again (gh exited {answer.code})")
    try:
        rows = rows_of(answer)
        there, overruled = is_there(args, rows), is_overruled(args, rows, review.since)
    except (ValueError, KeyError, TypeError) as error:
        review.state.say(f"the answer of {lookup[2]} could not be read ({error!r})")
        raise Withheld(f"the {what} could not be understood") from error
    if overruled and not there:
        raise Withheld(OVERRULED, STANDS)
    return there


def check_judged(review: Review, args: Sequence[str]) -> None:
    """:class:`Withheld` unless the pull request, read after the wait, has the head and the text its verdict judged."""
    text = Path(args[4]).read_text(encoding="utf-8")
    if "\n**Reused verdict:**" in text:  # the script also checked its diff, trackers and mode, and only it can
        raise Withheld("it was reused from an earlier run, and what allowed that may have changed")
    judged = judged_of(text)
    if len(judged) != 2:
        raise Withheld("it does not name the head and the text it judged")
    answer = run_read(review, ["pr", "view", args[2], "--json", "headRefOid,body"], OWN_CALL_SECONDS)
    if answer.code != 0:
        review.state.say(f"the pull request could not be read again before its verdict: gh {cause(answer)}")
        raise Withheld(f"the pull request could not be read again (gh exited {answer.code})")
    try:
        row = json.loads(answer.out)
        head, digest = str(row["headRefOid"]), hashlib.sha256((row["body"] or "").encode()).hexdigest()
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        review.state.say(f"the pull request read again before its verdict could not be understood ({error!r})")
        raise Withheld("the pull request read again could not be understood") from error
    now = [head, digest]
    review.state.say(f"the verdict judged head and text {judged}, and after the wait the pull request has {now}")
    if head != judged[0]:
        raise Withheld(f"the pull request has a new head, `{head[:12]}`", NEW_HEAD)
    if digest != judged[1]:
        raise Withheld("the text of the pull request is no longer the one it judged")


def look_again(review: Review, args: Sequence[str]) -> bool:
    """After a wait: whether the write is there already; ``False``: it may be sent now, else :class:`Withheld`."""
    while True:
        waits = len(review.state.waits())
        if effect_there(review, args):
            return True
        looked = len(review.state.waits())  # the lookup may have waited; the check after it is new all the same
        try:
            if is_comment(args):
                check_judged(review, args)
        except Withheld:
            if len(review.state.waits()) == looked or (review.state.folder / "gave-up").exists():
                raise
            continue  # it waited itself: another review may have posted since the comments were read
        if len(review.state.waits()) == waits:  # else a check waited itself, and the one before it is old in turn
            return False


def run_publication(review: Review, args: Sequence[str], seconds: float | None) -> Answer:
    """The verdict comment or its status: sent once, and once more only when it was refused and may still go out."""
    state, comment, call = review.state, is_comment(args), f"gh {' '.join(args[:3])}"
    mark: Path | None = None
    for tries in (1, 2):
        # The script writes the comment, then checks, then sends: a wait since the writing made those checks old.
        if tries == 2 or (comment and state.waited_since(Path(args[4]))):
            try:
                there = look_again(review, args)
            except Withheld as why:
                state.withhold(why, mark)
                return Answer(1, b"", f"{call} not sent after a wait for GitHub's call limit: {why}\n".encode())
            if there:
                answer = Answer(0, b"", b"")
                break
        answer = review.gh(args, None, seconds)
        if not limited(args, answer):
            break
        mark = mark or state.open_refusal()
        if tries == 2:
            wait, said = name_reset(review, args, answer.err, mark, tries)
            state.give_up(f"{call} was refused again, until {paris(review.clock() + wait)}: no third try ({said})")
            return answer
        if not wait_for_reset(review, args, answer.err, mark, tries):
            return answer
    if mark is not None:
        mark.unlink()
    if answer.code == 0 and comment:
        (state.folder / "published").touch()
    return answer


def run_call(review: Review, args: Sequence[str], seconds: float | None) -> Answer | None:
    """The answer of one ``gh`` call of the review; ``None`` for a call that is not this module's to handle."""
    publication = is_comment(args) or status_sha(args) is not None
    if review.state.until <= 0 or not (publication or gh_backoff.is_read_call(["gh", *args])):
        return None
    # No verdict over a read that GitHub refused, also when the reader went on without it or was killed as it waited.
    if (review.state.folder / "gave-up").exists() or (is_comment(args) and review.state.refusals()):
        ending = review.state.ending()
        return Answer(1, b"", f"gh {' '.join(args[:3])} not sent, because this review has stopped: "
                              f"{ending.reason if ending else 'see its log'}\n".encode())
    if publication:
        return run_publication(review, args, seconds)
    return run_read(review, args, seconds)


def finish(code: int, review: Review, env: Mapping[str, str]) -> None:
    """At the script's exit: when the call limit kept this review from publishing its verdict, say why on the PR.

    Sent once by GraphQL and, only when that was refused for the limit too, once by REST: they have separate limits.
    When neither is taken, the job fails without a verdict and ``review_lost_rerun`` starts it again. Where the verdict
    of another review stands, nothing is posted: a newer INFRASTRUCTURE comment would hide it and run this job again.
    """
    state, gh = review.state, review.gh
    ending = state.ending()
    if code in (0, 130, 143) or ending is None or (state.folder / "published").exists():
        return
    if ending.then != STANDS and blocked_meanwhile(gh, review.repo, review.since, env):
        ending = Ending(f"{ending.reason}; {OVERRULED}", STANDS)
    title = "did not run" if ending.reason.startswith("not reviewed") else "published no verdict"
    print(f"::error title=Agent Review {title}::{ending.reason}.", flush=True)
    if ending.then == STANDS:
        return
    number, repo, body = env["PR_NUMBER"], env["GITHUB_REPOSITORY"], comment_body(env, ending).encode()
    for args in (["pr", "comment", number, "--repo", repo, "--body-file", "-"],
                 ["api", "-X", "POST", f"repos/{repo}/issues/{number}/comments", "-F", "body=@-"]):
        answer = gh(args, body, OWN_CALL_SECONDS)
        if answer.code == 0:
            return
        print(f"::warning::that comment: gh {' '.join(args[:3])} {cause(answer)}", flush=True)
        if not limited(args, answer):
            return


def real_gh(env: Mapping[str, str]) -> str:
    """The ``gh`` behind the one of this review."""
    own = Path(env[STATE_ENV]).resolve() / "bin"
    path = os.pathsep.join(part for part in env["PATH"].split(os.pathsep) if part and Path(part).resolve() != own)
    found = shutil.which("gh", path=path)
    if found is None:
        raise SystemExit(f"agent-review-call-limit: gh is not on PATH behind {own}: {path}")
    return found


def runner(gh: str, env: Mapping[str, str]) -> Gh:
    # A repeated read and a lookup need GitHub's answer of now: the gh wrapper may keep one for a minute.
    child_env = {**env, "HSTACK_GH_POLL_FLOOR_SECONDS": "0"}

    def run(args: Sequence[str], stdin: bytes | None, seconds: float | None) -> Answer:
        process = subprocess.Popen([gh, *args], stdin=None if stdin is None else subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env)

        def ended(number: int, _frame: FrameType | None) -> None:
            process.kill()
            os._exit(128 + number)

        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, ended)
        try:
            out, err = process.communicate(stdin, timeout=seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            said = f"gh {' '.join(args[:3])} gave no answer in {seconds:.0f} s\n"
            return Answer(gh_backoff.TIMEOUT_RC, b"", said.encode())
        return Answer(process.returncode if process.returncode >= 0 else 128 - process.returncode, out, err)
    return run


def main(argv: Sequence[str], env: Mapping[str, str]) -> int:
    """``finish <exit status>``, or ``call <gh arguments>``."""
    gh, args, folder = real_gh(env), list(argv[1:]), Path(env[STATE_ENV])
    state = State(folder, float(env[MAX_WAIT_ENV]), float(env[UNTIL_ENV]))
    since = float((folder / "started").read_text(encoding="utf-8"))
    review = Review(runner(gh, env), state, env.get("GITHUB_REPOSITORY") or "{owner}/{repo}", since)
    if argv[0] == "finish":
        finish(int(args[0]), review, env)
        return 0
    reads_stdin = any(arg == "-" or arg.endswith("=@-") for arg in args)
    answer = None if reads_stdin else run_call(review, args, float(env[TRY_ENV]) if env.get(TRY_ENV) else None)
    if answer is None:
        os.execv(gh, [gh, *args])
    for stream, said in ((sys.stderr, answer.err), (sys.stdout, answer.out)):
        stream.buffer.write(said)
        stream.buffer.flush()
    return answer.code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], os.environ))
