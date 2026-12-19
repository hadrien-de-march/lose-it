"""Timestamp helpers for scripts/gc-orphaned-ci-stacks.sh.

Extracted from that script so it stays under the 400-line cap for new files,
and so the parsing — the part with genuine edge cases — is unit-testable
without a docker daemon.

The interesting case is that ``docker ... inspect --format`` does not emit one
format. Read off a real daemon (2026-08-15)::

    container  2026-08-15T01:51:47.327908604Z            RFC3339
    volume     2026-08-15T03:51:28+02:00                 RFC3339
    network    2026-08-11 03:21:25.146460964 +0200 CEST  Go default layout

The reaper asks for ``{{json .Created}}``, which marshals every type as
RFC3339; the Go layout is still accepted so that a revert to a bare
``{{.Created}}`` degrades to a correct answer rather than to a resource nothing
can date.
"""

from __future__ import annotations

import datetime as _dt
import re
import sys

#: Go's default layout, WITHOUT the trailing zone abbreviation.
#:
#: ``%Z`` only matches abbreviations the PLATFORM knows, so
#: ``+0200 CEST`` parses on a machine whose local zone is CEST and fails
#: everywhere else — including the Linux/UTC gate container, and including
#: this very host in WINTER, when Docker emits ``CET`` instead. A failed parse
#: returns ``None``, which is a KEEP signal, so the GC would silently stop
#: collecting rather than fail loud.
#:
#: The numeric offset is unambiguous and the abbreviation adds nothing to it,
#: so :func:`created_epoch` strips the abbreviation and parses ``%z`` alone.
_GO_LAYOUTS = ("%Y-%m-%d %H:%M:%S.%f %z", "%Y-%m-%d %H:%M:%S %z")

#: A trailing alphabetic zone abbreviation that FOLLOWS a numeric offset.
#: Anchored on the offset so a timestamp carrying ONLY an abbreviation (no
#: numeric offset, hence genuinely ambiguous) is left alone to fail the parse
#: and return the KEEP signal, rather than being silently reinterpreted.
_TRAILING_ZONE_ABBREV = re.compile(r"(?<=[+-]\d{4})\s+[A-Za-z]{2,5}$")


def created_epoch(raw: str) -> int | None:
    """Unix epoch for a docker creation timestamp, or None if unparseable.

    None is a KEEP signal for the caller, never "assume it is old".
    """
    text = raw.strip().strip('"')
    if not text:
        return None
    # Go prints NANOseconds; strptime %f and fromisoformat both cap at 6 digits.
    text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6], text, count=1)
    text = _TRAILING_ZONE_ABBREV.sub("", text)
    for layout in _GO_LAYOUTS:
        try:
            return int(_dt.datetime.strptime(text, layout).timestamp())
        except ValueError:
            pass
    try:
        return int(_dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def age_seconds(iso: str, *, now: _dt.datetime | None = None) -> int | None:
    """Seconds since an ISO-8601 UTC instant, or None if unparseable."""
    epoch = created_epoch(iso)
    if epoch is None:
        return None
    current = now or _dt.datetime.now(_dt.timezone.utc)
    return int(current.timestamp()) - epoch


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in ("created", "age"):
        print("usage: gc_stack_time.py {created|age} <timestamp>", file=sys.stderr)
        return 2
    result = created_epoch(argv[2]) if argv[1] == "created" else age_seconds(argv[2])
    # Empty output is the documented "unparseable" signal the shell tests for.
    if result is not None:
        print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
