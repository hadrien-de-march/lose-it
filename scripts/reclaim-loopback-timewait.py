#!/usr/bin/env python3
"""Root-free reclaim for loopback-only TIME_WAIT sockets.

This intentionally targets only 127.0.0.1 <-> 127.0.0.1 TIME_WAIT rows. It
does not touch external-endpoint corpses; those still require root-level network
state reset or a reboot.
"""

from __future__ import annotations

import argparse
import errno
import os
import socket
import struct
import subprocess
import sys
import time
from dataclasses import dataclass

LOOPBACK = "127.0.0.1"
DEFAULT_FLOOR = int(os.environ.get("HSTACK_RECLAIM_LOOPBACK_TW_FLOOR", "3000"))
DEFAULT_MAX_PASSES = int(os.environ.get("HSTACK_RECLAIM_LOOPBACK_TW_MAX_PASSES", "5"))
DEFAULT_MAX_PER_PASS = int(
    os.environ.get("HSTACK_RECLAIM_LOOPBACK_TW_MAX_PER_PASS", "10000")
)


@dataclass(frozen=True)
class TimeWaitRow:
    local_ip: str
    local_port: int
    foreign_ip: str
    foreign_port: int

    @property
    def loopback_only(self) -> bool:
        return self.local_ip == LOOPBACK and self.foreign_ip == LOOPBACK


def _parse_ipv4_endpoint(raw: str) -> tuple[str, int] | None:
    if raw in {"*.*", "*"}:
        return None
    parts = raw.rsplit(".", 1)
    if len(parts) != 2:
        return None
    host, port_raw = parts
    if not port_raw.isdigit():
        return None
    return host, int(port_raw)


def parse_netstat(text: str) -> list[TimeWaitRow]:
    rows: list[TimeWaitRow] = []
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 6 or not fields[0].startswith("tcp"):
            continue
        if fields[-1] != "TIME_WAIT":
            continue
        local = _parse_ipv4_endpoint(fields[3])
        foreign = _parse_ipv4_endpoint(fields[4])
        if local is None or foreign is None:
            continue
        rows.append(TimeWaitRow(local[0], local[1], foreign[0], foreign[1]))
    return rows


def read_time_wait_rows() -> list[TimeWaitRow]:
    proc = subprocess.run(
        ["netstat", "-an", "-p", "tcp"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "netstat failed")
    return parse_netstat(proc.stdout)


def _rst_linger() -> bytes:
    return struct.pack("ii", 1, 0)


def reclaim_one(row: TimeWaitRow, *, dry_run: bool = False) -> str:
    """Attempt one loopback TIME_WAIT assassination.

    Returns one of: targeted, live-owner, skipped-external, socket-error.
    """
    if not row.loopback_only:
        return "skipped-external"
    if dry_run:
        return "targeted"

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        try:
            sock.bind((row.foreign_ip, row.foreign_port))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                return "live-owner"
            return "socket-error"

        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, _rst_linger())
        except OSError:
            return "socket-error"
        sock.settimeout(0.2)
        try:
            sock.connect_ex((row.local_ip, row.local_port))
        except OSError:
            return "socket-error"
        return "targeted"
    finally:
        sock.close()


def _summarize_statuses(statuses: list[str]) -> dict[str, int]:
    keys = ("targeted", "live-owner", "skipped-external", "socket-error")
    return {key: statuses.count(key) for key in keys}


def run_reclaim(
    *,
    max_seconds: float,
    floor: int,
    max_passes: int,
    max_per_pass: int,
    dry_run: bool,
) -> tuple[int, int, int, dict[str, int]]:
    deadline = time.monotonic() + max_seconds
    all_rows = read_time_wait_rows()
    loopback_rows = [row for row in all_rows if row.loopback_only]
    initial = len(loopback_rows)
    if initial < floor:
        return initial, initial, 0, _summarize_statuses([])

    current, passes, statuses = _reclaim_until_settled(
        initial,
        deadline=deadline,
        floor=floor,
        max_passes=max_passes,
        max_per_pass=max_per_pass,
        dry_run=dry_run,
    )
    return initial, current, passes, _summarize_statuses(statuses)


def _reclaim_until_settled(
    initial: int,
    *,
    deadline: float,
    floor: int,
    max_passes: int,
    max_per_pass: int,
    dry_run: bool,
) -> tuple[int, int, list[str]]:
    """Run passes until the count drops below the floor, stalls, or time is up."""
    passes = 0
    statuses: list[str] = []
    current = initial
    while passes < max_passes and time.monotonic() < deadline:
        rows = [row for row in read_time_wait_rows() if row.loopback_only]
        if len(rows) < floor:
            current = len(rows)
            break
        statuses.extend(_reclaim_rows(rows[:max_per_pass], deadline=deadline, dry_run=dry_run))
        passes += 1
        if dry_run:
            current = len(rows)
            break
        next_count = len([row for row in read_time_wait_rows() if row.loopback_only])
        current = next_count
        if next_count >= len(rows):
            break
    return current, passes, statuses


def _reclaim_rows(rows: list[TimeWaitRow], *, deadline: float, dry_run: bool) -> list[str]:
    statuses: list[str] = []
    for row in rows:
        if time.monotonic() >= deadline:
            break
        statuses.append(reclaim_one(row, dry_run=dry_run))
    return statuses


def write_started_marker(path: str | None) -> None:
    """Record this process id in ``path`` as the reclaim START event.

    The CI heartbeat launches this helper in the background and must decide
    whether it really got running before it stamps a 10-minute cooldown over the
    attempt. Sampling the process table cannot answer that without choosing a
    wall-clock instant to sample at, and a loaded host beats any such instant
    (hstack#1520): the pid may not have exec-ed this script yet, or a reclaim
    that legitimately returned early (loopback count already below the floor)
    may already be gone. This marker is emitted by the reclaim itself, exactly
    once, immediately before the work starts, so the governor waits for an event
    that stays true instead of a window it can miss. The pid makes it
    unforgeable by an earlier run: the governor deletes the file before each
    launch and only accepts a marker naming the pid it just launched.

    No marker is requested when the helper is run by hand, so the argument is
    optional; a write that fails is deliberately NOT swallowed, because a
    silently absent marker would stall the governor instead of failing it.
    """
    if path is None:
        return
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Reclaim root-free loopback-only TIME_WAIT sockets."
    )
    parser.add_argument(
        "max_seconds",
        nargs="?",
        type=float,
        default=5.0,
        help="deadline for reclaim attempts, default: 5",
    )
    _add_threshold_args(parser)
    parser.add_argument("--dry-run", action="store_true", help="count targets without opening sockets")
    parser.add_argument(
        "--started-marker",
        default=None,
        help=(
            "file to record this process id in once the reclaim starts; the CI "
            "heartbeat waits for it as the launch-succeeded event"
        ),
    )
    return parser


def _add_threshold_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--floor",
        type=int,
        default=DEFAULT_FLOOR,
        help=f"no-op below this loopback TIME_WAIT count, default: {DEFAULT_FLOOR}",
    )
    parser.add_argument(
        "--max-passes",
        type=int,
        default=DEFAULT_MAX_PASSES,
        help=f"maximum reclaim passes, default: {DEFAULT_MAX_PASSES}",
    )
    parser.add_argument(
        "--max-per-pass",
        type=int,
        default=DEFAULT_MAX_PER_PASS,
        help=f"maximum rows to target per pass, default: {DEFAULT_MAX_PER_PASS}",
    )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.max_seconds <= 0:
        print("reclaim-loopback-timewait: max_seconds must be > 0", file=sys.stderr)
        return 2
    if args.floor < 0 or args.max_passes < 0 or args.max_per_pass <= 0:
        print("reclaim-loopback-timewait: invalid non-negative threshold", file=sys.stderr)
        return 2
    # After validation, so a rejected invocation never claims to have started.
    write_started_marker(args.started_marker)
    try:
        initial, final, passes, counts = run_reclaim(
            max_seconds=args.max_seconds,
            floor=args.floor,
            max_passes=args.max_passes,
            max_per_pass=args.max_per_pass,
            dry_run=args.dry_run,
        )
    except RuntimeError as exc:
        print(f"reclaim-loopback-timewait: {exc}", file=sys.stderr)
        return 3

    print(
        "loopback TIME_WAIT "
        f"{initial} -> {final} ({passes} pass(es), "
        f"targeted={counts['targeted']}, "
        f"live_owner={counts['live-owner']}, "
        f"skipped_external={counts['skipped-external']}, "
        f"errors={counts['socket-error']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
