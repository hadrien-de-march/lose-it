# gh-cached cache client, part 5 of 5: validating the response, serving it, and the client's top-level flow.
# Run by gh_cached_client.py IN ITS OWN GLOBALS, in file order (size cap, #1489): this is one
# program cut into consecutive slices, so every name here is the same module global it was
# when the program ran inline from gh-cached. Not importable on its own.
# ruff: noqa: F821

def fall_back_for_degraded(degraded, raw):
    """Leave this call to gh, saying why the daemon could not answer it.

    Never returns: both paths fall back. Split out of response_object for the
    30-line cap, and it is a clean split because the caller decides PRESENCE
    while this decides only which words go out.
    """
    if isinstance(degraded, str) and degraded.strip():
        fall_back(
            f"gh-cached: daemon at {SOCKET_PATH} reports it cannot answer "
            f"this call: {degraded} Running gh instead."
        )
    fall_back(
        f"gh-cached: daemon at {SOCKET_PATH} marked this response degraded "
        f"but gave no reason for it ({degraded!r}), so what it could not "
        f"answer is unknown and the response cannot be trusted either way. "
        f"Running gh instead. {raw}"
    )


def response_object(line, raw):
    """Return the reply as a response OBJECT, or fall back loudly.

    Parsing only proves the bytes were JSON, not that they were a RESPONSE:
    [] is valid JSON and raised AttributeError on .get, which killed the client
    before any diagnostic, and {} was quieter still, printing nothing and
    exiting 1 — a failure gh never produced. So shape and field PRESENCE are
    settled here, before any value is read.
    """
    try:
        resp = json.loads(line)
    except Exception as exc:
        fall_back(
            f"gh-cached: daemon at {SOCKET_PATH} returned a malformed "
            f"response ({type(exc).__name__}: {exc}). {raw}"
        )
    if not isinstance(resp, dict):
        fall_back(
            f"gh-cached: daemon at {SOCKET_PATH} returned a JSON "
            f"{type(resp).__name__} where a response object was expected. {raw}"
        )
    # A daemon that CANNOT answer says so, and this is the whole point of
    # asking rather than assuming: gh api returns whatever the endpoint does,
    # and a body that is not text cannot cross this protocol. The daemon used
    # to substitute replacement characters and send them under gh own exit
    # status, so the caller acted on mangled bytes with nothing marked
    # degraded (round-15 review). Read BEFORE the fields, because the fields
    # of such a response are deliberately empty.
    #
    # PRESENCE is what triggers the fallback, not the shape of the value. A
    # daemon that sets this field is saying it could not answer, and a field
    # that arrives malformed -- `"degraded": true`, say -- was ignored
    # entirely, so a deliberately blank refusal was served as a healthy empty
    # success (round-16 review). The shape only decides which words go out.
    if "degraded" in resp:
        fall_back_for_degraded(resp["degraded"], raw)
    missing = [name for name in ("rc", "stdout", "stderr") if name not in resp]
    if missing:
        # Every response the daemon can emit carries all three fields, so an
        # object without them did not come from a daemon speaking this
        # protocol. Defaulting them was the bug.
        fall_back(
            f"gh-cached: daemon at {SOCKET_PATH} returned a response object "
            f"missing the required field(s) {missing}. {raw}"
        )
    return resp


def checked_types(resp, raw):
    """Return (stdout, stderr, rc) once each field is the type it claims."""
    out, err, rc = resp["stdout"], resp["stderr"], resp["rc"]
    # bool is an int subclass, so it has to be excluded explicitly: a response
    # of {"rc": true} would otherwise be silently accepted as exit 1.
    if (
        not isinstance(out, str)
        or not isinstance(err, str)
        or isinstance(rc, bool)
        or not isinstance(rc, int)
    ):
        fall_back(
            f"gh-cached: daemon at {SOCKET_PATH} returned a response object "
            f"whose fields are the wrong types (stdout={type(out).__name__}, "
            f"stderr={type(err).__name__}, rc={type(rc).__name__}; expected "
            f"str, str, int). {raw}"
        )
    return out, err, rc


def checked_reproducible(out, err, raw):
    """Refuse a body this client could not write back out byte for byte."""
    # A str is not yet REPRODUCIBLE BYTES. JSON can carry an escaped lone
    # surrogate (\ud800 with no pair), which decodes into a str that no UTF-8
    # encoder will accept -- and the whole promise this client makes is to
    # reproduce gh byte for byte, so the write at the other end raised
    # UnicodeEncodeError and produced a Python traceback where a healthy
    # CACHED response was expected (round-14 review). gh cannot emit one, so
    # the response is malformed rather than merely unusual, and the answer is
    # the same as for every other malformed response: run gh.
    #
    # A CURRENT daemon announces that case as "degraded" and sends nothing,
    # so reaching here means an older one is in service. Kept for exactly
    # that: the two halves of this protocol are deployed separately.
    for field_name, field in (("stdout", out), ("stderr", err)):
        try:
            field.encode("utf-8")
        except UnicodeEncodeError as exc:
            fall_back(
                f"gh-cached: daemon at {SOCKET_PATH} sent a {field_name} this "
                f"client cannot reproduce byte for byte ({exc}). A lone "
                f"surrogate is not something gh can emit, so the response is "
                f"malformed; running gh instead. {raw}"
            )


def validated_fields(resp, raw):
    """Return (stdout, stderr, rc) once TYPE, BYTES and RANGE are all proven.

    The fields are present by the time this runs; what is still unsettled is
    whether they are the right types, whether the body is bytes this client
    can reproduce, and whether the status is one a process can actually carry.
    """
    out, err, rc = checked_types(resp, raw)
    checked_reproducible(out, err, raw)
    return out, err, checked_status(rc, raw)


def checked_status(rc, raw):
    """Return the status to exit with, or fall back if it is not one.

    An int is not yet a SHELL STATUS. A process status is eight bits, so an
    exit of 256 truncates to 0 and an exit of -1 truncates to 255: a response
    carrying rc 256 would have reported SUCCESS for a call this client never
    ran and never marked as degraded. Range is part of the response SHAPE and
    not a repair to apply afterwards.
    """
    if rc < 0:
        # A NEGATIVE status is the one out-of-range value that carries
        # meaning: it is how Python reports a child killed by a signal, so a
        # daemon that has not yet learned to translate it sends -15 for a gh
        # killed by SIGTERM. Refusing the response re-ran that gh uncached --
        # a cacheable call executed twice, and a signal death reported as a
        # client-side protocol fault (round-13 review). A shell reports the
        # same death as 128+signal, so that is what this returns. It is a
        # translation, not a guess, and it is ANNOUNCED, because the daemon
        # should be doing it and a silent repair is how the old daemon stays
        # in service forever.
        #
        # Only a REAL signal number, though. `rc: -1000` is not a death any
        # subprocess reports; accepting it returned 255 plus whatever output
        # the response carried, as though gh had produced them (round-14
        # review). Signals run
        # 1..MAX_SIGNAL_NUMBER, so the translation lands at or below 192 and
        # needs no clamp -- the bound is what keeps it in range, and a clamp
        # here would be the silent repair the paragraph above refuses.
        if rc < -MAX_SIGNAL_NUMBER:
            fall_back(
                f"gh-cached: daemon at {SOCKET_PATH} reported rc {rc}, which "
                f"is negative but is not a signal number (signals are "
                f"1-{MAX_SIGNAL_NUMBER}), so it is not a death any process "
                f"reports and cannot be reproduced. Running gh instead. {raw}"
            )
        translated = 128 - rc
        warn(
            f"gh-cached: daemon at {SOCKET_PATH} reported rc {rc}, which is a "
            f"SIGNAL status and not a process exit status. Reproducing it as "
            f"{translated} (128+signal), the way a shell reports the same "
            f"death. The daemon should send that itself; restart it to pick "
            f"up a version that does."
        )
        rc = translated
    if rc > 255:
        fall_back(
            f"gh-cached: daemon at {SOCKET_PATH} reported rc {rc}, which is "
            f"outside the 0-255 range a process exit status can represent, so "
            f"it cannot be reproduced without silently changing it."
        )
    return rc


def serve():
    """Round-trip the request and return a reply this client may reproduce.

    Every path that cannot produce one calls fall_back, which does not return,
    so a caller that gets a value back has a response that is proven parseable,
    an object, complete, correctly typed and in range.
    """
    line = request_response_line()
    raw = f"Raw response (first 200 chars): {line[:200]!r}"
    resp = response_object(line, raw)
    fields = validated_fields(resp, raw)
    announce_staleness(resp)
    return fields


def announce_staleness(resp):
    """Say so when the daemon served an answer it marked as NOT current.

    Under budget throttling the daemon serves an EXPIRED entry rather than
    spend quota on a miss, and flags it with `stale` and its `age_s`. Reading
    only rc, stdout and stderr presented that expired stdout as current, with
    nothing said anywhere -- a cache that stopped answering truthfully must
    SAY SO, on the response path as much as on the autostart path.

    PRESENCE triggers it, as for `degraded`: any value but an explicit false
    is the daemon saying the answer is old, and a malformed flag is not a
    reason to stay quiet. The body is still served, because stale-while-
    throttled is the designed answer and re-running gh would spend the very
    budget the throttle is protecting.
    """
    if resp.get("stale", False) is False:
        return
    age = resp.get("age_s")
    if isinstance(age, bool) or not isinstance(age, (int, float)):
        age_text = f"of unknown age (age_s={age!r})"
    else:
        age_text = f"{age:.0f}s old"
    warn(
        f"gh-cached: daemon at {SOCKET_PATH} served a STALE cached answer, "
        f"{age_text}, past its freshness TTL because the GitHub API budget is "
        f"throttled. The output below may not reflect the current state; "
        f"re-run once the rate limit resets, or set HSTACK_GH_CACHE_DISABLE=1 "
        f"to bypass the cache."
    )


if not is_socket(SOCKET_PATH):
    # No daemon at all. Windowed, because this condition holds on EVERY call
    # for as long as the daemon is down, and an unconditional notice would bury
    # the output of whatever the caller was actually doing. Bounded, because
    # past the window it re-announces: a degradation that persists for a day
    # announces itself through that day, and no code path here may suppress a
    # diagnostic permanently.
    # One remedy per notice, and the right one: the daemon-start advice belongs
    # ONLY to the ordinary absent-socket case.
    remedy = SOCKET_PATH_UNUSABLE_REMEDY or (
        "Start it with [gh-cache-daemon.sh start], or set "
        "HSTACK_GH_CACHE_DISABLE=1 to opt out deliberately."
    )
    warn_windowed(
        f"{SOCKET_PATH}.nocache-warned",
        f"gh-cached: no cache daemon is serving [{SOCKET_PATH}]. Every gh "
        f"call in this repo is now hitting the GitHub API UNCACHED and "
        f"uncounted against the shared budget. {remedy} The exit status below "
        f"is the exit status of gh itself: a cache failure never becomes a "
        f"non-zero status.",
    )
    exec_gh()

try:
    served_out, served_err, served_rc = serve()
except Exception as exc:
    # Exception, NOT BaseException. KeyboardInterrupt and SystemExit are
    # terminal INTENTIONS, not faults to be recovered from: catching them here
    # routed a Ctrl-C pressed to cancel the request into fall_back, which then
    # started the very gh call the caller had just asked to stop. Everything
    # else in here is a fault, and a fault in the only thing standing between
    # the caller and gh must still end in gh running rather than in a python
    # traceback and a status gh never produced.
    fall_back(
        f"gh-cached: the cache client hit an unhandled "
        f"{type(exc).__name__} ({exc}) while talking to the daemon at "
        f"{SOCKET_PATH}."
    )

# Past this point the response is validated and nothing can fall back, so the
# first byte written to stdout is also the last decision this client makes.
# Written as BYTES: the answer is gh output, and re-encoding it through an
# interpreter that may be configured for ASCII is how a healthy cached
# response becomes an exception instead of an answer.
write_as_utf8_bytes(sys.stdout, served_out)
# The transported stderr goes through the same best-effort writer as the
# diagnostics, for the same reason one line down: the status a caller reads
# must be the status gh produced. On the served path there is no exec left to
# defeat, but a raising write here would still replace served_rc with an
# interpreter status, which is the identical defect at the identical cost.
write_stderr(served_err)
sys.exit(served_rc)
