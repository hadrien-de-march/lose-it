"""The outcome of one dependency audit: its exit code, its table and its JSON."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from .config import Settings
from .model import SEVERITIES, UNKNOWN, Hole, Inventory, at_or_over, upgrade_step, version_key

CLEAN = 0
HOLES = 10
UNREADABLE = 11
UNRESOLVED = 12
EXPIRED = 13
#: What each exit code says; 2 is a wrong option or wrong settings.
STATUS = {
    CLEAN: "clean",
    HOLES: "holes",
    UNREADABLE: "advisories-unreadable",
    UNRESOLVED: "unresolved",
    EXPIRED: "acceptance-expired",
}
_UPGRADE_COLUMNS = ("package", "version", "holes", "worst", "upgrade to", "declared in", "direct", "used at")
_COLUMNS = ("package", "version", "advisory", "severity", "fixed in", "declared in", "direct", "used at")


@dataclass
class Outcome:
    """Everything one run found; ``unreadable`` says why the advisories could not be read, when they could not."""

    inventory: Inventory
    settings: Settings
    today: dt.date
    holes: list[Hole]
    unreadable: str = ""
    commit: tuple[str, dt.date] | None = None

    def blocking(self) -> list[Hole]:
        """The holes at or over the threshold that nobody accepted."""
        return [hole for hole in self.holes
                if not hole.accepted and at_or_over(hole.advisory.severity, self.settings.fail_on)]

    def code(self) -> int:
        """The exit code: the most serious result wins, and the JSON holds them all."""
        if self.unreadable:
            return UNREADABLE
        if self.blocking():
            return HOLES
        if self.settings.expired(self.today):
            return EXPIRED
        return UNRESOLVED if self.inventory.unresolved else CLEAN

    def problems(self) -> list[str]:
        """Why the exit code is not 0, one line per reason."""
        blocking = len(self.blocking())
        return [
            *([f"the advisories could not be read: {self.unreadable}"] if self.unreadable else []),
            *([f"{blocking} known holes at or over {self.settings.fail_on}"] if blocking else []),
            *(f"accepted entry {one.id} ended {one.until}: {one.reason}" for one in self.settings.expired(self.today)),
            *(f"{manifest} is unresolved: {' '.join(why.split())}" for manifest, why in self.inventory.unresolved),
        ]

    def counts(self) -> dict[str, int]:
        """The holes nobody accepted, by severity, the most severe first."""
        levels = [hole.advisory.severity for hole in self.holes if not hole.accepted]
        return {level: levels.count(level) for level in (*reversed(SEVERITIES), UNKNOWN)}

    def as_json(self) -> dict[str, object]:
        """The whole outcome for another program."""
        return {
            "status": STATUS[self.code()],
            "exit_code": self.code(),
            "date": self.today.isoformat(),
            **self._commit_json(),
            "fail_on": self.settings.fail_on,
            "unreadable": self.unreadable,
            "packages": len({(one.ecosystem, one.name, one.version) for one in self.inventory.packages}),
            "manifests": sorted(set(self.inventory.manifests)),
            "counts": self.counts(),
            "holes": [_hole_json(hole, self.settings.fail_on) for hole in _sorted(self.holes)],
            "expired": [{"id": one.id, "reason": one.reason, "until": one.until.isoformat()}
                        for one in self.settings.expired(self.today)],
            "unresolved": [{"manifest": where, "why": why} for where, why in self.inventory.unresolved],
            "left_out": [{"manifest": where, "package": name, "why": why}
                         for where, name, why in self.inventory.left_out],
            "not_covered": [{"file": where, "what": what} for where, what in self.inventory.not_covered],
        }

    def _commit_json(self) -> dict[str, object]:
        if self.commit is None:
            return {"commit": "", "committed": "", "commit_age_days": None}
        sha, day = self.commit
        return {"commit": sha, "committed": day.isoformat(), "commit_age_days": (self.today - day).days}


def _sorted(holes: list[Hole]) -> list[Hole]:
    order = {level: rank for rank, level in enumerate((*reversed(SEVERITIES), UNKNOWN))}
    return sorted(holes, key=lambda one: (bool(one.accepted), order[one.advisory.severity], not one.package.runtime,
                                          one.package.manifest, one.package.name, one.package.version,
                                          one.advisory.id))


def _hole_json(hole: Hole, fail_on: str) -> dict[str, object]:
    package, advisory = hole.package, hole.advisory
    return {
        "package": package.name, "version": package.version, "ecosystem": package.ecosystem,
        "manifest": package.manifest, "direct": package.direct, "runtime": package.runtime,
        "advisory": advisory.id, "aliases": list(advisory.aliases), "severity": advisory.severity,
        "fixed": advisory.fixed, "step": hole.step(), "summary": advisory.summary, "accepted": hole.accepted,
        "blocking": not hole.accepted and at_or_over(advisory.severity, fail_on),
    }


def markdown(report: dict[str, object]) -> str:
    """The report as a page: the counts, the table, then all that was not checked."""
    parts = [headline(report)]
    if report["commit"]:
        parts.append(f"Read at commit {report['commit']} of {report['committed']}, "
                     f"{report['commit_age_days']} days old.")
    holes = report["holes"]
    if holes:
        parts.append(_table(_COLUMNS, [_row(hole) for hole in holes]))
    parts += notes(report)
    return "\n\n".join(parts) + "\n"


def headline(report: dict[str, object]) -> str:
    """One line: what was read and what it found."""
    if report["unreadable"]:
        return f"**The advisories could not be read, so nothing is known:** {report['unreadable']}"
    found = ", ".join(f"{count} {level}" for level, count in report["counts"].items() if count) or "no known hole"
    return (f"**{found}** in {report['packages']} packages from {len(report['manifests'])} manifests "
            f"(threshold: {report['fail_on']}).")


def blocking_upgrades(report: dict[str, object]) -> list[dict[str, object]]:
    """The holes at or over the threshold that nobody accepted, one row per package version and manifest.

    ``to`` is the highest of the versions that fix its holes, and ``unfixed`` counts the holes no version fixes yet.
    """
    groups: dict[tuple[str, str, str, str], list[dict[str, object]]] = {}
    for hole in report["holes"]:
        if hole["blocking"]:
            key = (str(hole["manifest"]), str(hole["ecosystem"]), str(hole["package"]), str(hole["version"]))
            groups.setdefault(key, []).append(hole)
    rows = []
    for (manifest, _, package, version), holes in groups.items():
        fixes = sorted((str(one["fixed"]) for one in holes if one["fixed"]), key=version_key)
        target = fixes[-1] if fixes else None
        # The report lists the most severe hole first.
        rows.append({"manifest": manifest, "package": package, "version": version, "count": len(holes),
                     "worst": holes[0]["severity"], "to": target, "step": upgrade_step(version, target),
                     "unfixed": len(holes) - len(fixes), "direct": holes[0]["direct"], "runtime": holes[0]["runtime"]})
    return rows


def upgrade_table(rows: list[dict[str, object]]) -> str:
    """``blocking_upgrades`` as a Markdown table."""
    lines = []
    for row in rows:
        target = f"{row['to']} ({row['step']})" if row["to"] else "no fix yet"
        if row["to"] and row["unfixed"]:
            target += f", {row['unfixed']} without a fix"
        lines.append([str(row["package"]), str(row["version"]), str(row["count"]), str(row["worst"]), target,
                      str(row["manifest"]), *_use(row)])
    return _table(_UPGRADE_COLUMNS, lines)


def _use(row: dict[str, object]) -> list[str]:
    return ["direct" if row["direct"] else "transitive", "run time" if row["runtime"] else "development only"]


def _table(columns: tuple[str, ...], rows: list[list[str]]) -> str:
    return "\n".join([_line(columns), _line(["---"] * len(columns)), *map(_line, rows)])


def _line(cells: tuple[str, ...] | list[str]) -> str:
    return "| " + " | ".join(str(cell).replace("|", "\\|") for cell in cells) + " |"


def _row(hole: dict[str, object]) -> list[str]:
    fixed = f"{hole['fixed']} ({hole['step']})" if hole["fixed"] else "no fix yet"
    severity = f"{hole['severity']}, accepted {hole['accepted']}" if hole["accepted"] else str(hole["severity"])
    return [str(hole["package"]), str(hole["version"]), str(hole["advisory"]), severity, fixed, str(hole["manifest"]),
            *_use(hole)]


def notes(report: dict[str, object]) -> list[str]:
    """All that was not checked, by name, one paragraph per kind."""
    kinds = [
        ("Accepted entries past their end date (renew or remove them)",
         [f"{one['id']}, ended {one['until']}: {one['reason']}" for one in report["expired"]]),
        ("Unresolved, not checked", [f"{one['manifest']}: {one['why']}" for one in report["unresolved"]]),
        ("Left out, not from a public registry",
         [f"{one['manifest']}: {one['package']} ({one['why']})" for one in report["left_out"]]),
        ("Not covered by this check", sorted({f"{one['file']}: {one['what']}" for one in report["not_covered"]})),
    ]
    return [f"**{title}:**\n" + "\n".join(f"- {line}" for line in lines) for title, lines in kinds if lines]
