"""What a slim image's script manifest must list: the contract ``image_manifest_check.py`` judges.

Pure: a :class:`Snapshot` in, findings out, whether it was read from a working tree or from a git tree. Python
sources are parsed, never imported.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

from image_manifest_config import ImageManifest


class ContractUnreadableError(RuntimeError):
    """The contract could not be read; that is never the same as clean."""


@dataclass(frozen=True)
class Finding:
    """One way a manifest falls short.

    ``identity`` is what the finding is ABOUT (the image, the kind and the paths), never a count or a list of
    callers, so a defect the base already carries stays inherited when a change edits something around it.
    """

    image: str
    kind: str
    key: str
    message: str

    @property
    def identity(self) -> tuple[str, str, str]:
        return (self.image, self.kind, self.key)


@dataclass(frozen=True)
class Snapshot:
    """What the contract reads for one image."""

    manifest_text: str
    script_files: frozenset[str]  # every file under scripts_dir, relative to it
    script_sources: Mapping[str, str]  # each listed *.py that exists -> its source
    caller_sources: Mapping[str, str]  # each declared caller -> its text


def listed_paths(manifest_text: str) -> frozenset[str]:
    lines = (line.strip() for line in manifest_text.splitlines())
    return frozenset(line for line in lines if line and not line.startswith("#"))


def listed_sources(manifest_text: str, script_files: frozenset[str]) -> list[str]:
    """The listed Python files that exist: the sources the contract parses."""
    return sorted(path for path in listed_paths(manifest_text) & script_files if path.endswith(".py"))


def _module_files(dotted: str, script_files: frozenset[str]) -> set[str]:
    """The files importing ``dotted`` (relative to the scripts directory) executes: packages, then the module."""
    parts = [part for part in dotted.split(".") if part]
    found = {"/".join(parts[:depth]) + "/__init__.py" for depth in range(1, len(parts) + 1)}
    return (found | {"/".join(parts) + ".py"}) & script_files


def _absolute(name: str, package: str) -> str:
    """A dotted import relative to the scripts directory; a bare ``import x`` works for a script run from there."""
    return name[len(package) + 1:] if name.startswith(package + ".") else "" if name == package else name


def _from_modules(node: ast.ImportFrom, relative: str, package: str) -> set[str]:
    """The dotted names ``from X import a, b`` may load: X itself, and X.a and X.b, which may be submodules."""
    base = _absolute(node.module or "", package)
    if node.level:
        parents = PurePosixPath(relative).parent.parts
        kept = parents[:max(0, len(parents) - (node.level - 1))]
        base = ".".join([*kept, *([node.module] if node.module else [])])
    return {base, *(f"{base}.{alias.name}" for alias in node.names)}


def local_imports(relative: str, source: str, image: ImageManifest, script_files: frozenset[str]) -> set[str]:
    """Every file under the scripts directory that ``relative`` imports, in any spelling and at any depth."""
    try:
        tree = ast.parse(source, filename=f"{image.scripts_dir}/{relative}")
    except (SyntaxError, ValueError) as exc:
        raise ContractUnreadableError(f"{image.scripts_dir}/{relative} does not parse: {exc}") from exc
    dotted: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            dotted.update(_absolute(alias.name, image.package) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            dotted.update(_from_modules(node, relative, image.package))
    return {path for name in dotted for path in _module_files(name, script_files)} - {relative}


def _shape_findings(image: ImageManifest, snapshot: Snapshot) -> list[Finding]:
    rule = f"{image.manifest} must hold one unique, nonblank path per line"
    counts = Counter(line.strip() for line in snapshot.manifest_text.splitlines())
    found = []
    if counts.pop("", 0):
        found.append(Finding(image.name, "shape", "blank", f"{rule}: it has a blank line"))
    if any(line.startswith("#") for line in counts):
        found.append(Finding(image.name, "shape", "comment", f"{rule}: it has a comment line"))
    found += [Finding(image.name, "shape", f"duplicate:{path}", f"{rule}: {path} is listed {count} times")
              for path, count in sorted(counts.items()) if count > 1 and not path.startswith("#")]
    return found


def _listing_findings(image: ImageManifest, snapshot: Snapshot, listed: frozenset[str]) -> list[Finding]:
    absent = [Finding(image.name, "entrypoint", path, f"{image.manifest} omits the image's entrypoint {path}")
              for path in sorted(set(image.entrypoints) - listed)]
    return absent + [
        Finding(image.name, "missing-file", path,
                f"{image.manifest} names {path}, which is not a file under {image.scripts_dir}/")
        for path in sorted(listed - snapshot.script_files)]


def _import_findings(image: ImageManifest, snapshot: Snapshot, listed: frozenset[str]) -> list[Finding]:
    return [Finding(image.name, "missing-import", f"{relative}->{imported}",
                    f"{image.scripts_dir}/{relative} imports {image.scripts_dir}/{imported}, which "
                    f"{image.manifest} does not list")
            for relative, source in sorted(snapshot.script_sources.items())
            for imported in sorted(local_imports(relative, source, image, snapshot.script_files) - listed)]


def _invoked(image: ImageManifest, snapshot: Snapshot) -> dict[str, set[str]]:
    """``file -> callers`` for every ``-m <package>.<x>`` a declared caller runs.

    A declared caller that runs none is refused by name, whatever the other callers run: it moved or changed its
    spelling, and what it runs now would go unchecked.
    """
    # A shell writes `-m x`; an argument list writes `"-m", "x"`.
    pattern = re.compile(rf"-m[\"']?[\s,]+[\"']?{re.escape(image.package)}\.([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)")
    modules = {caller: pattern.findall(text) for caller, text in snapshot.caller_sources.items()}
    silent = sorted(caller for caller, found in modules.items() if not found)
    if silent:
        raise ContractUnreadableError(
            f"{', '.join(silent)}, declared as caller of image {image.name}, runs no `-m {image.package}.<x>`: "
            "the check would pass having checked nothing there; correct image_manifests")
    invoked: dict[str, set[str]] = {}
    for caller, found in modules.items():
        for module in found:
            path = module.replace(".", "/")
            main = f"{path}/__main__.py"
            invoked.setdefault(main if main in snapshot.script_files else f"{path}.py", set()).add(caller)
    return invoked


def findings(image: ImageManifest, snapshot: Snapshot) -> tuple[Finding, ...]:
    """Every way ``image``'s manifest falls short of what the image runs."""
    listed = listed_paths(snapshot.manifest_text)
    helpers = [Finding(image.name, "caller-module", path,
                       f"{', '.join(sorted(callers))} runs {path} with `-m` inside the {image.name} image, but "
                       f"{image.manifest} does not list it")
               for path, callers in sorted(_invoked(image, snapshot).items()) if path not in listed]
    return (*_shape_findings(image, snapshot), *_listing_findings(image, snapshot, listed),
            *_import_findings(image, snapshot, listed), *helpers)
