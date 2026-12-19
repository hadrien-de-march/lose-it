# gh-cached cache client, part 1 of 5: the request, the knob readers, the diagnostic writers and the dedup window and clock.
# Run by gh_cached_client.py IN ITS OWN GLOBALS, in file order (size cap, #1489): this is one
# program cut into consecutive slices, so every name here is the same module global it was
# when the program ran inline from gh-cached. Not importable on its own.
# ruff: noqa

"""The gh cache client: resolve, dedup, serve — or BECOME gh, loudly.

Everything the wrapper knows how to get wrong lives here rather than in the
shell above, because here a knob is an int, a digest is hashlib, a clock is
time.time() and a failure is an exception. The shell has already established
that this interpreter runs, so nothing below has to defend against being
unable to compute.
"""
import hashlib
import json
import os
import pathlib
import socket
import stat
import sys
import time

# The arguments as the kernel handed them over, not as some channel encoded
# them. See ARGV DOES NOT TRAVEL THROUGH HERE in the shell above: this used to
# be a json.loads of an interpreter stdout capture, which is a parse that can
# fail at the one point where nothing can still run gh faithfully -- the shell
# has already exec-ed away and this process does not know the arguments it
# would need to become gh with.
argv = sys.argv[1:]
req = {"op": "exec", "argv": ["gh", *argv]}
if os.environ.get("HSTACK_GH_CACHE_BYPASS") == "1":
    req["bypass"] = True

CONSEQUENCE = (
    " This call is therefore running UNCACHED against the shared GitHub API "
    "budget. The exit status below is the exit status of gh itself: a cache "
    "failure never becomes a non-zero status.\n"
)

REPO_VAR_HEAD = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
REPO_VAR_BODY = REPO_VAR_HEAD | frozenset("0123456789_")
WINDOW_KNOB = "HSTACK_GH_CACHE_DEDUP_WINDOW_SECONDS"
CLOCK_KNOB = "HSTACK_GH_CACHE_CLOCK_EPOCH"

# The bound is stated in DIGITS rather than as a numeric maximum so the refusal
# can name it without evaluating the very literal whose value is in question.
# 18 digits is the widest count that stays inside a signed 64-bit range, which
# is what every OTHER reader of these knobs (the shell, awk, the daemon host)
# evaluates in, so the bound is the narrowest one all readers agree on.
MAX_KNOB_DIGITS = 18

# The dedup window has a SECOND bound, and it is the one that matters
# operationally. 18 digits keeps a value inside the range every reader agrees
# on, but 999999999999999999 seconds is still a window that lapses billions of
# years from now: the first occurrence announces and nothing ever announces
# again. "Bounded" has to mean bounded within the life of the incident, not
# within int64, or the contract is satisfied by a number that delivers exactly
# the permanent silence it forbids (round-5 review MEDIUM). One DAY is the
# ceiling because the re-announce rule is stated in days -- a degradation that
# persists for a day announces itself through that day -- so a window that
# outlives a day cannot honour it.
MAX_WINDOW_SECONDS = 86400

#: Longest decimal field this client will convert from a cache stamp name.
#: The CPython int() conversion raises ValueError past 4300 digits, and the
#: sweep walks directory names anyone can create, so it needs a bound that a
#: name this client wrote can never reach. window and bucket are epoch-derived:
#: 32 digits is generous by orders of magnitude.
MAX_STAMP_FIELD_DIGITS = 32

#: Highest signal number a negative subprocess status may encode. The Linux
#: realtime signals run to 64, which is the widest of the platforms this
#: wrapper runs on; 128+64 is 192, still inside a shell status.
MAX_SIGNAL_NUMBER = 64


SHAPE_REASON = (
    "is not a plain unpadded decimal integer, so it does not name one "
    "unambiguous number: text is not a count at all, and a leading zero is "
    "read as OCTAL by a shell and as DECIMAL here, which is a setting that "
    "means two different numbers to two readers of the same value"
)
RANGE_REASON = (
    "is a decimal integer but exceeds the %d-digit bound this wrapper accepts. "
    "Python integers are unbounded, so an over-wide window would simply never "
    "lapse and the degradation it suppresses would go quiet FOREVER — the "
    "permanent silence this wrapper exists to prevent — while every other "
    "reader of the same value evaluates it in a 64-bit range and WRAPS it to "
    "an unrelated number instead" % MAX_KNOB_DIGITS
)
WINDOW_CEILING_REASON = (
    "is a usable number but exceeds the %d-second (one day) ceiling this "
    "wrapper accepts for a dedup window. A window is allowed to make a "
    "repeated degradation quiet; it is not allowed to make one quiet for "
    "longer than anybody is watching, and a window that lapses after this "
    "host has been rebooted many times is a permanent silence wearing a "
    "bound. The knob is refused rather than clamped, because a clamp is a "
    "silent repair of the very setting whose value is in question"
    % MAX_WINDOW_SECONDS
)
ZERO_REASON = (
    "is a zero-length window, and the window is a divisor, so it would abort "
    "the arithmetic it feeds"
)

# A knob has THREE states, not two, and collapsing the outer two is how a
# broken setting bought itself silence. UNSET means the operator expressed no
# opinion and the default answers it. None means the operator DID express one
# and it cannot be used, so dedup is withdrawn and every occurrence is
# announced. An int is a usable value. Returning None for both outer states
# would make an unset knob disable dedup; returning the default for both would
# make a typo activate dedup on a value nobody chose, which is the case this
# sentinel exists to keep apart.
KNOB_UNSET = object()


def write_as_utf8_bytes(stream, text):
    """Put ``text`` on ``stream`` as UTF-8 BYTES, not as re-encoded text.

    The text layer of a stream encodes with whatever the interpreter was
    configured for, and that is not always UTF-8: under an ASCII locale --
    LC_ALL=C, a launchd job, a cron entry -- sys.stdout.encoding is ascii, and
    writing a single character gh emitted outside that range raises. The
    payload is not this client to re-encode: it is what gh produced, and the
    promise this whole wrapper makes is to reproduce gh byte for byte. Going
    through the byte buffer keeps that promise on every locale.

    That mattered exactly here because the payload had just been widened: the
    strict UTF-8 decode and the LF-only frame split were added so a response
    carrying U+2028 survives, and the write at the other end would then have
    raised on an ASCII interpreter -- turning a healthy CACHED response into a
    Python status 1 with no output, which is a failure gh never produces
    (agent-review round 11 on hstack#1559).

    The text path stays as the fallback for a stream that has no buffer, which
    is what a test double or a wrapped stream may be.
    """
    buffer = getattr(stream, "buffer", None)
    if buffer is None:
        stream.write(text)
    else:
        buffer.write(text.encode("utf-8"))
    stream.flush()


def write_stderr(text):
    """Push one DIAGNOSTIC to stderr, best effort, and never raise.

    The guarantee this whole client rests on is that every path it cannot
    serve ends in gh RUNNING. The report that it cannot serve is written
    immediately before that exec, so a raising write is a report that DEFEATS
    the thing it exists to report: with stderr closed by the caller
    (gh-cached --version 2>&-) sys.stderr is None, and the AttributeError
    ended this process before exec_gh was ever reached — no gh, and a status
    from the interpreter rather than from gh. The diagnostic is best effort;
    the exec is not. A channel the caller deliberately shut is not a fault
    this wrapper may charge to the call.

    Nothing is retried, re-routed or remembered when the write fails: the only
    channel for saying that stderr cannot be written is stderr. Telling a
    closed stderr apart from a write that failed for some other reason would
    take a guess, and there is no different action to take once told. Every
    failure here is absorbed, because a partial absorption would leave exactly
    the hole this function closes. Exception and not BaseException, for the
    reason stated at the serve() guard below: a KeyboardInterrupt is a
    terminal INTENTION, not a fault to swallow.

    stdout deliberately does NOT go through here. A lost diagnostic costs
    visibility that a closed stderr already gave up; a lost stdout would be a
    lost ANSWER handed back as success, which is a different bug.

    Absorbed is not the same as unreported. The RESULT is returned, because
    exactly one caller has a decision to make about it: warn_windowed buys
    silence for a whole window with a claim, and silence bought for an
    announcement that never reached anybody is the permanent-silence failure
    this wrapper exists to reveal. Everyone else ignores it, as before.
    """
    stream = sys.stderr
    if stream is None:
        return False
    try:
        write_as_utf8_bytes(stream, text)
    except Exception:
        # Absorbing the exception is only half of it. The text is still queued
        # on a stream that cannot take it, and the interpreter flushes
        # sys.stderr AGAIN while shutting down, outside any handler; CPython
        # answers a failed shutdown flush with exit 120. That would put the
        # very defect this function closes back on the one path with no exec
        # to protect it — the SERVED response, where the status is a number
        # this client promised to reproduce. Dropping the reference is what
        # leaves shutdown nothing to flush. Measured with a closed fd 2: a
        # daemon-served rc 42 came back as 120 until this line existed.
        sys.stderr = None
        return False
    return True


def warn(text):
    """Write one diagnostic line to stderr, unbuffered.

    Flushed immediately because most callers of this client end in an execvp,
    and an unflushed buffer does not survive one.

    Returns whether the line actually landed; see write_stderr.
    """
    return write_stderr(text + "\n")


def reject_knob(name, value, reason):
    """Name the knob, quote the value, state the bound it broke."""
    warn(
        f"gh-cached: {name} is set to [{value}], which {reason}. Ignoring it "
        f"and reporting every degradation instead of deduping them. Set "
        f"{name} to an unpadded decimal of at most {MAX_KNOB_DIGITS} digits, "
        f"or unset it for the default."
    )


def read_knob(name):
    """Return the validated int, KNOB_UNSET when unset, or None when unusable.

    None means unusable, never "use a repaired value": a knob that cannot be
    read is reported by name and then dropped, because silently repairing an
    operator typo is how the wrong number stays invisible.

    Where UNSET stops and SET begins is decided on the RAW value, with no
    strip() in front of the emptiness test. A knob was previously called unset
    whenever it stripped to nothing, so a value of one space activated the
    default window, suppressed every later notice, and printed nothing at all
    about the setting that did it — the permanent silence this wrapper exists
    to prevent, reached through a typo that is invisible in an env dump. Empty
    is the one spelling of unset that every other reader agrees on, because
    that is exactly what a shell ${VAR:-default} substitutes for; whitespace is
    NOT one of those spellings to a shell, and it is not one here either. A
    value made of spaces is therefore a value the operator SET, it is validated
    like any other, and it is refused by name and by quoted content.
    """
    raw = os.environ.get(name, "")
    if raw == "":
        return KNOB_UNSET
    if not (raw.isascii() and raw.isdigit()) or (raw != "0" and raw.startswith("0")):
        reject_knob(name, raw, SHAPE_REASON)
        return None
    if len(raw) > MAX_KNOB_DIGITS:
        reject_knob(name, raw, RANGE_REASON)
        return None
    return int(raw)


def dedup_window():
    """Seconds a repeated degradation stays quiet, or None for never quiet.

    Deduping is the window only job, so losing it must cost noise, not
    silence: warn_windowed treats None as "announce". The unset case is the
    sentinel read_knob returns rather than a second emptiness test written
    here, so there is exactly one definition of unset in this client and no
    way for the two to drift apart.
    """
    window = read_knob(WINDOW_KNOB)
    if window is KNOB_UNSET:
        return 900
    if window == 0:
        reject_knob(WINDOW_KNOB, os.environ[WINDOW_KNOB], ZERO_REASON)
        return None
    if window is None:
        # read_knob already reported it by name; None means unusable, and an
        # unusable window is never quiet. Guarded before the ceiling compare
        # because None is not orderable against an int.
        return None
    if window > MAX_WINDOW_SECONDS:
        reject_knob(WINDOW_KNOB, os.environ[WINDOW_KNOB], WINDOW_CEILING_REASON)
        return None
    return window


def dedup_clock():
    """The epoch the dedup buckets are indexed by, or None for never quiet.

    An UNSET knob is the ordinary case and time.time() answers it. A knob that
    is SET but unusable is NOT that case, and substituting the wall clock for
    it was a silent repair of exactly the kind reject_knob exists to refuse:
    the rejection was printed, the dedup kept working on a clock the operator
    never asked for, and every later notice was suppressed by it — a knob typo
    that reports itself once and then goes quiet, which is the permanent
    silence this wrapper exists to prevent.

    So dedup is a privilege that takes BOTH a usable window and a usable
    clock, and losing either one costs noise rather than silence. read_knob
    has already named the knob and quoted the value by the time None comes
    back, so there is nothing to add here.
    """
    clock = read_knob(CLOCK_KNOB)
    if clock is KNOB_UNSET:
        return int(time.time())
    if clock is not None:
        # A PINNED clock never advances, so the bucket index never changes.
        # That USED to mean one announcement silenced the condition for as
        # long as the value stayed set -- not for a window, but forever, and
        # reachable by setting a knob whose purpose is to make the window
        # testable. The claim now also has to be RECENT in real time
        # (claim_is_within_the_window), so the bound holds here too and this
        # notice is about which half of the test is doing the work rather than
        # about a silence to watch out for (round-12 and round-15 review).
        warn(
            f"gh-cached: {CLOCK_KNOB} is set to [{clock}], which PINS the "
            f"dedup clock: the bucket index never advances, so repeats are "
            f"suppressed by REAL elapsed time alone and a condition still "
            f"re-announces once the window has passed. Unset it outside tests."
        )
    return clock


WINDOW = dedup_window()
CLOCK = dedup_clock()

# A degraded dedup is its OWN condition with its OWN diagnostic. Folding the
# reason into the cache-outage message is what buries it: that message is about
# the daemon, so a reader scanning it for the daemon has no reason to notice a
# clause about mkdir. The CONDITION re-announces on every call; the CAUSE is
# stated once per process, and a process-local set dies with the process, so
# every run says it again. Stating it once is not suppression, and it
# deliberately does not route through the stamp machinery that just broke.
DEDUP_CAUSE_SEEN = set()
