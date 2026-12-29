"""Which changed files are byte-exact hstack-managed renders, so the size caps skip them.

WHY (hstack#2674)
=================
A consumer's ``hstack sync`` ADDS canonical files. The diff-scoped gate reads an
added file as new code, so a canonical module at 400 lines, or a canonical
function over the cap, fails the consumer's ``quality`` lane on bytes the
consumer cannot change: its drift guard refuses any edit to a managed path.
Canonical bytes are size-policed where they are authored, in hstack.

WHAT IS SKIPPED
===============
A changed path is skipped only when ALL of these hold:

* it is a key of ``.hstack-rendered-hashes.json`` at the HEAD revision (the
  ledger ``hstack sync`` writes: path -> SHA-256 of the rendered UTF-8 text);
* its HEAD bytes hash to exactly that value, so a consumer-modified managed
  file stays gated;
* the head entry is one the drift guard has verified: either identical at the
  BASE ledger, or the change is a render — ``hstack_version`` differs between
  the base and head ``.hstack.yaml`` (a sync) or the base has no ledger at all
  (a first adoption, honoured only under ``--require-managed-ledger``).
  Those are exactly the cases where
  ``check_managed_drift.sh`` re-renders and byte-verifies the ledger, so a
  non-sync PR cannot exempt its own file by writing it into the ledger.
  When a setting of ``.hstack.yaml`` changed and ``hstack_version`` did not,
  a new or changed entry counts once that same script, run here by
  ``function_size_cap_render.py``, has proved the head the exact render of
  the pinned tag (hstack#7873).

CONSUMER vs HSTACK ITSELF
=========================
hstack carries no ledger, so it can never skip anything and keeps gating its
own files exactly as before. A ledger's ABSENCE therefore never relaxes the
gate: without one every file is measured. It cannot be the consumer switch on
its own, because a consumer whose ledger went missing would then silently look
like hstack. The consumer declares itself instead: the rendered consumer CI
step passes ``--require-managed-ledger``, and under it an absent ledger is a
loud error. A ledger that is present but unreadable is an error in every mode.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Iterable
from pathlib import Path

from function_size_cap_config import KnobError
from function_size_cap_git import WORKING_TREE, _untracked_files, changed_paths, paths_in_revision, read_revision
from function_size_cap_render import rendered_by_a_setting

#: The ledger ``hstack sync`` writes (``hstack.conflict.HASHES_FILENAME``).
LEDGER_PATH = ".hstack-rendered-hashes.json"
#: The consumer config whose ``hstack_version`` marks a sync.
CONFIG_PATH = ".hstack.yaml"


class LedgerError(KnobError):
    """The managed-file ledger is missing where required, or unreadable.

    A ``KnobError`` so the gate's existing config-error path reports it and
    exits 2, the same as a malformed ``quality:`` block.
    """


def _exists(repo_root: Path, revision: str, path: str) -> bool:
    if revision == WORKING_TREE:
        return (repo_root / path).is_file()
    return path in paths_in_revision(repo_root, revision)


def _blob_bytes(repo_root: Path, revision: str, path: str) -> bytes:
    """Raw bytes, never decoded text: the ledger hashes exact bytes."""
    if revision == WORKING_TREE:
        return (repo_root / path).read_bytes()
    completed = subprocess.run(
        ["git", "-C", str(repo_root), "cat-file", "blob", f"{revision}:{path}"], capture_output=True, check=False
    )
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", "replace").strip() or "<no stderr>"
        raise LedgerError(f"cannot read {path} at {revision} to verify its ledger hash: {stderr}")
    return completed.stdout


def parse_ledger(text: str, source: str) -> dict[str, str]:
    """A ledger body as ``{path: sha256}``; anything else raises :class:`LedgerError`."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise LedgerError(f"{source}: invalid JSON ({error}); re-run `hstack sync` to rewrite it") from error
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise LedgerError(f"{source}: expected a JSON object of path -> sha256 strings; re-run `hstack sync`")
    return data


def _label(revision: str) -> str:
    return "the working tree" if revision == WORKING_TREE else revision[:12]


def read_ledger(repo_root: Path, revision: str) -> dict[str, str] | None:
    """The ledger at ``revision``; ``None`` only when it is genuinely absent there."""
    if not _exists(repo_root, revision, LEDGER_PATH):
        return None
    return parse_ledger(read_revision(repo_root, revision, LEDGER_PATH), f"{LEDGER_PATH} at {_label(revision)}")


def pinned_version(repo_root: Path, revision: str) -> str | None:
    """``hstack_version`` declared by ``.hstack.yaml`` at ``revision``, or ``None``."""
    if not _exists(repo_root, revision, CONFIG_PATH):
        return None
    import yaml  # The gate already requires PyYAML for its knobs (function_size_cap_config).

    try:
        loaded = yaml.safe_load(read_revision(repo_root, revision, CONFIG_PATH))
    except yaml.YAMLError as error:
        raise LedgerError(f"{CONFIG_PATH} at {_label(revision)} does not parse: {error}") from error
    value = loaded.get("hstack_version") if isinstance(loaded, dict) else None
    return None if value is None else str(value)


def _candidates(repo_root: Path, base: str, head: str) -> list[str]:
    """Changed Python paths: the only files either cap measures."""
    names = changed_paths(repo_root, base, head)
    if head == WORKING_TREE:
        names.extend(_untracked_files(repo_root))
    return sorted({name for name in names if name.endswith(".py")})


def _trusted_entries(
    repo_root: Path, base: str, head: str, head_ledger: dict[str, str], *, required: bool
) -> dict[str, str]:
    """The head entries the drift guard has verified (see the module docstring).

    A ledger the base lacks is trusted only in a declared consumer: in hstack,
    which has none, a PR committing one must not exempt its own files.
    """
    base_ledger = read_ledger(repo_root, base)
    if base_ledger is None:
        return head_ledger if required else {}
    if pinned_version(repo_root, base) != pinned_version(repo_root, head):
        return head_ledger
    return {path: digest for path, digest in head_ledger.items() if base_ledger.get(path) == digest}


def verified_managed_paths(
    repo_root: Path, base: str, head: str, *, required: bool, notes: list[str], paths: Iterable[str] | None = None
) -> frozenset[str]:
    """Changed paths whose head bytes are exactly the managed render the ledger records.

    ``paths`` replaces the changed Python files as the candidates, for a gate that reads other files
    (``check_doc_citations.py`` passes every governance document, changed or not).

    Appends to ``notes`` every path it skips and every managed path it keeps
    gating because its bytes or its entry could not be trusted, so a run that
    skipped anything always says what it skipped.
    """
    head_ledger = read_ledger(repo_root, head)
    if head_ledger is None:
        if required:
            raise LedgerError(
                f"--require-managed-ledger: {LEDGER_PATH} is absent at the head revision. A consumer's sync "
                "writes it; without it no canonical file can be told apart from consumer code. Re-run `hstack sync`."
            )
        return frozenset()
    trusted = _trusted_entries(repo_root, base, head, head_ledger, required=required)
    has_base = _exists(repo_root, base, LEDGER_PATH)  # a first ledger is an adoption, never a changed setting
    skipped: set[str] = set()
    candidates = sorted(set(paths)) if paths is not None else _candidates(repo_root, base, head)
    present = None if head == WORKING_TREE else paths_in_revision(repo_root, head)  # one listing, not one per path
    for path in candidates:
        if path not in head_ledger or not (_exists(repo_root, head, path) if present is None else path in present):
            continue
        exact = hashlib.sha256(_blob_bytes(repo_root, head, path)).hexdigest() == head_ledger[path]
        if exact and (path in trusted or (has_base and rendered_by_a_setting(repo_root, base, head))):
            skipped.add(path)
        else:
            notes.append(f"{path} is in {LEDGER_PATH} but not a verified byte-exact render here; it stays gated")
    if skipped:
        notes.append(f"skipped {len(skipped)} byte-exact hstack-managed file(s): {', '.join(sorted(skipped))}")
    return frozenset(skipped)
