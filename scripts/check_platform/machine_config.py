"""The machines the board watches and what each one declares: ``actor_budgets.machines`` of ``.hstack.yaml``.

The machines themselves are not listed again. They are the ones the actor budgets already measure: this host
(``actor_budgets.history``) under the name ``this_host``, the CI boxes of ``linux_runners.pool.guest_boxes`` and the
research boxes of ``actor_budgets.remote.research.hosts``. The optional block says what each must keep free and how
much of it must be in use; without it every default below applies::

    actor_budgets:
      machines:
        max_age_hours: 2             # an older measure is no reading: the machine is UNKNOWN
        disk_warn_used_percent: 90   # the df bands of a machine with no declared disk floor
        disk_fail_used_percent: 95
        ram_floor_percent: 10        # of its RAM, for a machine with no `ram_floor_gib`
        under_minutes: 90            # under its CPU share this long: FAIL (shorter: WARN)
        ci_disk_alert_gib: 5         # a CI box with less free disk is told to the room; 0: never
        notify_member: <member>      # the room member the watch tells; absent: the watch is off
        hosts:
          <machine>:
            disk_floor_gib: 15       # FAIL under it; replaces the df bands
            disk_need_gib: 30        # WARN under it: what the work this machine must take needs
            ram_floor_gib: 2         # FAIL when less is available
            cpu_share_percent: 85    # the share of its cores that must be in use; 0: none
            under_minutes: 180
            paused: "why"            # its use is not graded while this text stands
            provider_name: <name>    # its name at the cloud provider, when it differs
            owner: <member>          # who the watch tells instead of `notify_member`
            owner_room: <room>       # where, when not in the first `check_platform.room_listeners` entry's room

A key this reader does not know, a malformed value and a machine nobody measures are refused naming the key.
"""

from __future__ import annotations

import importlib
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

KEY = "actor_budgets.machines"
THIS_HOST = "this_host"
_NUMBERS = {"max_age_hours": 2.0, "disk_warn_used_percent": 90.0, "disk_fail_used_percent": 95.0,
            "ram_floor_percent": 10.0, "under_minutes": 90.0, "ci_disk_alert_gib": 5.0}
_PERCENTS = ("disk_warn_used_percent", "disk_fail_used_percent", "ram_floor_percent", "cpu_share_percent")
_POSITIVE = ("max_age_hours", "under_minutes")  #: a zero would never be fresh, or would FAIL at one reading
_HOST_NUMBERS = ("disk_floor_gib", "disk_need_gib", "ram_floor_gib", "cpu_share_percent", "under_minutes")
_HOST_TEXTS = ("paused", "provider_name", "owner", "owner_room")


@dataclass(frozen=True)
class Machine:
    """What one machine declares; ``None`` or ``""`` is not declared."""

    disk_floor_gib: float | None = None
    disk_need_gib: float | None = None
    ram_floor_gib: float | None = None
    cpu_share_percent: float | None = None
    under_minutes: float | None = None
    paused: str = ""
    provider_name: str = ""
    owner: str = ""
    owner_room: str = ""


@dataclass(frozen=True)
class MachinesConfig:
    """The validated block, every default resolved."""

    max_age_hours: float = _NUMBERS["max_age_hours"]
    disk_warn_used_percent: float = _NUMBERS["disk_warn_used_percent"]
    disk_fail_used_percent: float = _NUMBERS["disk_fail_used_percent"]
    ram_floor_percent: float = _NUMBERS["ram_floor_percent"]
    under_minutes: float = _NUMBERS["under_minutes"]
    ci_disk_alert_gib: float = _NUMBERS["ci_disk_alert_gib"]
    notify_member: str = ""
    hosts: Mapping[str, Machine] = field(default_factory=dict)

    def of(self, name: str) -> Machine:
        return self.hosts.get(name, Machine())


def _number(raw: Mapping[object, object], name: str, key: str, path: Path) -> float:
    budgets = importlib.import_module("actor_budgets_config")
    value = float(budgets._number(raw[name], f"{key}.{name}", path, name in _POSITIVE))
    if name in _PERCENTS and value > 100:
        raise budgets.ConfigError(f"{path}: `{key}.{name}` is a percentage, found {raw[name]!r}")
    return value


def _machine(raw: object, key: str, path: Path) -> Machine:
    budgets = importlib.import_module("actor_budgets_config")
    block = budgets._mapping(raw, key, path)
    budgets._unknown(block, (*_HOST_NUMBERS, *_HOST_TEXTS), key, path)
    numbers = {name: _number(block, name, key, path) for name in _HOST_NUMBERS if name in block}
    texts = {name: str(budgets._text(block, name, key, path, required=True)) for name in _HOST_TEXTS if name in block}
    if "owner_room" in texts and "owner" not in texts:
        raise budgets.ConfigError(f"{path}: `{key}.owner_room` names a room but `{key}.owner` names nobody to tell")
    return Machine(
        disk_floor_gib=numbers.get("disk_floor_gib"), disk_need_gib=numbers.get("disk_need_gib"),
        ram_floor_gib=numbers.get("ram_floor_gib"), cpu_share_percent=numbers.get("cpu_share_percent"),
        under_minutes=numbers.get("under_minutes"), paused=texts.get("paused", ""),
        provider_name=texts.get("provider_name", ""), owner=texts.get("owner", ""),
        owner_room=texts.get("owner_room", ""))


def parse(raw: object, path: Path, known: Collection[str]) -> MachinesConfig:
    """The block, or every default when absent. ``known`` are the machines the actor budgets measure."""
    budgets = importlib.import_module("actor_budgets_config")
    block = budgets._mapping(raw, KEY, path)
    budgets._unknown(block, (*_NUMBERS, "notify_member", "hosts"), KEY, path)
    numbers = {name: _number(block, name, KEY, path) for name in _NUMBERS if name in block}
    hosts = budgets._mapping(block.get("hosts"), f"{KEY}.hosts", path)
    stray = sorted(str(name) for name in hosts if name not in known)
    if stray:
        raise budgets.ConfigError(f"{path}: `{KEY}.hosts` names machine(s) {', '.join(stray)} that nothing "
                                  f"measures; measured: {', '.join(sorted(known))}")
    member = budgets._text(block, "notify_member", KEY, path, required=True) if "notify_member" in block else ""
    config = MachinesConfig(**numbers, notify_member=member, hosts={
        str(name): _machine(entry, f"{KEY}.hosts.{name}", path) for name, entry in hosts.items()})
    if config.disk_warn_used_percent > config.disk_fail_used_percent:
        raise budgets.ConfigError(f"{path}: `{KEY}.disk_warn_used_percent` ({config.disk_warn_used_percent:g}) must "
                                  f"not be over `disk_fail_used_percent` ({config.disk_fail_used_percent:g})")
    return config
