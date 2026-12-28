"""Entry point of the gh-cached cache client (size cap, #1489).

gh-cached used to run this program inline with ``python3 -S -c``. It now runs this file, which executes the
consecutive slices of that one program, in order, in THIS module's globals: the same names, the same
top-level statements in the same order, so the program behaves as it did inline. Every slice is read and
compiled before any runs; a missing, unreadable or broken one is reported and the call becomes gh, never a
half-run client.
"""
import os
import sys

_PARTS = ('gh_cached_client_knobs.py', 'gh_cached_client_stamps.py', 'gh_cached_client_resolve.py', 'gh_cached_client_socket.py', 'gh_cached_client_serve.py')
_HERE = os.path.dirname(os.path.abspath(__file__))


def _become_gh_because_client_is_unusable(reason):
    """Run gh with the original arguments. The diagnostic is best effort: a closed or broken stderr must never
    stop gh from running, as the inline client guaranteed."""
    try:
        stream = sys.stderr
        if stream is not None:
            stream.write(
                "gh-cached: the cache client is unusable (" + reason + "). This call runs UNCACHED against the "
                "shared GitHub API budget. The exit status below is the exit status of gh itself: a cache "
                "failure never becomes a non-zero status.\n"
            )
            stream.flush()
    except Exception:  # noqa: S110  # why: the diagnostic must not stand between the caller and gh
        pass
    finally:
        os.execvp("gh", ["gh", *sys.argv[1:]])


def _load_parts():
    """Compile every slice up front; any failure names the slice and the error."""
    missing = [name for name in _PARTS if not os.path.isfile(os.path.join(_HERE, name))]
    if missing:
        _become_gh_because_client_is_unusable("missing next to " + _HERE + ": " + ", ".join(missing))
    compiled = []
    for name in _PARTS:
        path = os.path.join(_HERE, name)
        try:
            with open(path, encoding="utf-8") as handle:
                compiled.append(compile(handle.read(), path, "exec"))
        except (OSError, SyntaxError, ValueError, UnicodeDecodeError) as exc:
            _become_gh_because_client_is_unusable("cannot load " + path + ": " + type(exc).__name__ + ": " + str(exc))
    return compiled


if __name__ == "__main__":
    for _code in _load_parts():
        exec(_code, globals())
