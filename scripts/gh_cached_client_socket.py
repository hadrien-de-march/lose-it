# gh-cached cache client, part 4 of 5: the socket probe and the request/response round trip.
# Run by gh_cached_client.py IN ITS OWN GLOBALS, in file order (size cap, #1489): this is one
# program cut into consecutive slices, so every name here is the same module global it was
# when the program ran inline from gh-cached. Not importable on its own.
# ruff: noqa: F821

# Resolution is guarded the same way serving is, because the guarantee this
# client rests on is about the CLIENT and not about one of its phases: on every
# condition it cannot serve, it BECOMES gh. Working out WHERE the call is being
# made from is a condition like any other. Unguarded, a deleted working
# directory ended this process at the assignment below — before a byte of
# diagnostic, before gh ran, and on a cacheable call, so the status the caller
# read came from the interpreter rather than from gh. Exception and not
# BaseException, for the reason stated at the serve() guard.
try:
    SOCKET_PATH = resolve_socket_path()
except Exception as exc:
    fall_back(
        f"gh-cached: the cache socket for this call could not be resolved "
        f"({type(exc).__name__}: {exc}), so there is no daemon to ask."
    )


def report_uninspectable_socket_path(path, exc):
    """Warn (windowed) that the socket path could not be stat-ed, and return the remedy for the notice.

    Split out of is_socket for the size cap (#1489); same warning, same remedy text.
    """
    warn_windowed(
        f"{path}.statfail-warned",
        f"gh-cached: [{path}] could not be inspected "
        f"({type(exc).__name__}: {exc}), so this call cannot tell a "
        f"stopped daemon from a socket path that is itself broken. It is "
        f"treated as no daemon, and the remedy is that OS error and not "
        f"the daemon start below.",
    )
    return (
        f"That path could not be inspected at all ({type(exc).__name__}: "
        f"{exc}), so whether a daemon could serve here is unknown and "
        f"starting one is NOT the remedy -- fix that OS error first."
    )


def is_socket(path):
    """True when the path exists AND is a socket.

    A name that is simply not there is the ORDINARY no-daemon case, and the
    notice that follows already says so — there is no cause to add. Every OTHER
    stat failure is a detected fault whose cause exists nowhere else: a symlink
    loop at HSTACK_GH_CACHE_SOCK, or a directory this caller may not traverse,
    would otherwise be reported as a stopped daemon, which is a different
    problem with a different remedy. Windowed on its own base so it accompanies
    the no-daemon notice under the same re-announce rule instead of repeating
    on every call.

    A path that EXISTS but is not a socket is a third case, and it used to
    return the same False as a missing name. The operator was then told to
    start a daemon that could never bind, because bind() creates this name and
    a regular file, directory or FIFO already holds it. It now says which type
    is in the way, under the same window.
    """
    # Declared once, as Python requires: two branches below assign it.
    global SOCKET_PATH_UNUSABLE_REMEDY
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return False
    except OSError as exc:
        SOCKET_PATH_UNUSABLE_REMEDY = report_uninspectable_socket_path(path, exc)
        return False
    if stat.S_ISSOCK(mode):
        return True
    # The path EXISTS and is not a socket, which the no-daemon notice below
    # cannot describe: starting the daemon will not help, because bind() has to
    # create this name and something else already holds it. Naming the type is
    # the whole remedy — a regular file is usually a redirection that went to
    # HSTACK_GH_CACHE_SOCK by mistake, a directory is usually a path built with
    # a missing final component, and a FIFO is usually a hand-made mkfifo left
    # behind. Collapsing all three into "no daemon" sent the operator to start
    # a daemon that would fail to bind for a reason nothing had reported.
    SOCKET_PATH_UNUSABLE_REMEDY = (
        f"That path is a {path_type_name(mode)}, not a socket, and bind() has "
        f"to CREATE the name -- so no daemon can serve here until it is "
        f"removed, and starting one will NOT help. Remove or rename it (or "
        f"point HSTACK_GH_CACHE_SOCK elsewhere), then start the daemon."
    )
    return False


# Why this socket path is unusable for a reason OTHER than "no daemon has
# started yet", as a ready-to-print remedy -- or None when it really is the
# ordinary absent-socket case. The no-daemon notice reads exactly this, because
# "start the daemon" is the wrong advice for every other reason and printing
# both in one log tells the operator to do something that cannot work.
#
# It holds the REMEDY rather than a noun. An earlier version held the occupying
# file TYPE, which fixed the occupied-path case and left the un-inspectable one
# (a symlink loop or an untraversable HSTACK_GH_CACHE_SOCK) still emitting the
# contradiction it was introduced to remove: that branch had no type to report,
# so it fell through to "Start it with ..." right after saying the OS error was
# the remedy (round-7 review MEDIUM). Every branch that answers "not a usable
# socket" now supplies its own sentence, so a new branch cannot silently
# inherit the daemon-start advice.
SOCKET_PATH_UNUSABLE_REMEDY = None


def path_type_name(mode):
    """Name the occupying file type, so the message can say which one it is."""
    for predicate, name in (
        (stat.S_ISDIR, "directory"),
        (stat.S_ISREG, "regular file"),
        (stat.S_ISFIFO, "FIFO"),
        (stat.S_ISCHR, "character device"),
        (stat.S_ISBLK, "block device"),
    ):
        if predicate(mode):
            return name
    return f"file of an unrecognized type (st_mode {mode:#o})"


def socket_round_trip():
    """Send the request and return every byte the daemon sent back.

    Any transport failure calls fall_back, which does not return, so a caller
    that gets a value back really did reach a daemon.
    """
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(100.0)
        client.connect(SOCKET_PATH)
        client.sendall((json.dumps(req) + "\n").encode("utf-8"))
        chunks = []
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        client.close()
    except OSError as exc:
        # Never silent. A daemon that died mid-flight is exactly the condition
        # that used to be invisible. KeyboardInterrupt is NOT caught here: a
        # caller who pressed Ctrl-C asked for the request to STOP, and running
        # gh uncached instead would start the very operation they cancelled.
        fall_back(
            f"gh-cached: cannot reach the cache daemon at {SOCKET_PATH} "
            f"({type(exc).__name__}: {exc})."
        )
    return b"".join(chunks)


def strictly_decoded_reply(payload):
    """The reply decoded as strict UTF-8; an undecodable one falls back to gh (fall_back does not return).

    Split out of request_response_line for the size cap (#1489).
    """
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        fall_back(
            f"gh-cached: daemon at {SOCKET_PATH} returned a reply that is not "
            f"valid UTF-8 ({exc}), so it cannot be reproduced without "
            f"substituting characters gh never emitted. Raw response (first "
            f"200 bytes): {payload[:200]!r}."
        )


def request_response_line():
    """Round-trip the request and return the first reply line.

    The bytes are decoded STRICTLY. errors="replace" was the one failure in
    this file that was neither loud nor absent but WRONG AND CONFIDENT: every
    undecodable byte became U+FFFD, the substituted text parsed as perfectly
    good JSON, and the corrupted stdout was handed to the caller carrying the
    daemon success status and no diagnostic at all. A caller cannot detect
    that, cannot repair it, and has nothing to compare it against. A reply
    this client cannot decode is a MALFORMED RESPONSE like any other shape it
    cannot reproduce, so it takes the same route as the rest of them: say so,
    name the socket, and BECOME gh, which returns the real answer.
    """
    payload = socket_round_trip()
    data = strictly_decoded_reply(payload)
    # Split on the WIRE delimiter, which is LF and only LF. str.splitlines also
    # breaks on U+2028, U+2029, \v, \f and friends, none of which delimit
    # anything in this protocol -- so a perfectly valid response carrying one of
    # them inside gh stdout was cut short, failed to parse as JSON, and took the
    # malformed-response fallback: gh re-run uncached, against a reply that was
    # never malformed (round-5 review MEDIUM). The daemon frames one response
    # per LF; this reads exactly that frame.
    if not data.strip():
        return ""
    frame, delimiter, remainder = data.partition("\n")
    if delimiter and not frame.strip():
        # The payload used to be stripped before it was split, which deleted
        # leading delimiters -- so a reply whose FIRST frame was empty read as
        # a single healthy frame and never reached the multi-frame refusal
        # below. An empty frame is the same desynchronisation that one says is
        # unknowable: a daemon writing twice, or a foreign process on the
        # socket, with this client silently picking the frame it liked
        # (round-13 review). Whitespace is trimmed AFTER the framing now, not
        # before it, so the wire delimiter is read as it was sent.
        fall_back(
            f"gh-cached: daemon at {SOCKET_PATH} returned an EMPTY first "
            f"response frame followed by more bytes, so the reply is not one "
            f"response to one request and which frame answers this call is not "
            f"knowable here. Raw response (first 200 bytes): {payload[:200]!r}."
        )
    if delimiter and remainder.strip():
        # Bytes AFTER the first frame are not surplus to be discarded. One
        # request gets one response, so a second frame means the reply is not
        # the thing this protocol describes -- a desynchronised connection, a
        # daemon writing twice, a foreign process on the socket -- and taking
        # the first object and dropping the rest presents whichever answer
        # arrived first as a healthy cached result. That is the confident-wrong
        # failure this client refuses everywhere else: the caller cannot see
        # it, cannot repair it, and has nothing to compare it against. Named
        # and re-run against gh, like every other malformed shape.
        fall_back(
            f"gh-cached: daemon at {SOCKET_PATH} returned {1 + len(remainder.strip().split(chr(10)))} "
            f"response frames for one request, and one request has exactly one "
            f"response, so which of them answers this call is not knowable "
            f"here. Extra bytes after the first frame (first 200): "
            f"{remainder[:200]!r}."
        )
    return frame
