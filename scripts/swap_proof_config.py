"""The ``swap_proof`` settings of ``.hstack.yaml``: which command runs the test of ``scripts/swap-proof.sh``.

``swap_proof.py`` reads them at every run. ``load_config`` (so ``hstack sync`` and every other command) validates the
section with this same parser, imported from its packaged copy (``src/hstack/swap_proof_policy.py``).

* ``test_command``: the argv prefix the ``--test`` arguments are appended to, started at the root of the throwaway
  copy. The default tests the copy's exact commit on a CI runner. A command that runs tests on this host is a choice a
  repository writes down here, never a fallback.
* ``red_exit``: the status that command gives when a test ran and FAILED (1 for pytest). Any other non-zero status is a
  runner that broke, which proves nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

CONFIG = ".hstack.yaml"
SECTION = "swap_proof"
KEYS = ("test_command", "red_exit")
DEFAULT_TEST_COMMAND = ("bash", "scripts/gated-pytest.sh", "--remote", "--")
DEFAULT_RED_EXIT = 1
#: "No result, retry later" and "the remote tests passed, their cleanup did not": the exact-commit route's own statuses
#: (``agent_pytest_remote.EXIT_REFUSED`` and ``EXIT_RESULT_OK_CLEANUP_FAILED``).
NO_RESULT = 75
REMOTE_GREEN = 76


class SwapProofConfigError(Exception):
    """The settings cannot be read; the message names the file and the key."""


@dataclass(frozen=True)
class Settings:
    """The validated settings."""

    test_command: tuple[str, ...] = DEFAULT_TEST_COMMAND
    red_exit: int = DEFAULT_RED_EXIT

    def is_green(self, status: int) -> bool:
        """Whether ``status`` says that every test passed."""
        return status == 0 or (status == REMOTE_GREEN and "--remote" in self.test_command)


def red_exit(value: object, named: str) -> int:
    """``value`` as the status of a failed test; 0 is green and 75 is "no result", so neither can mean red."""
    if not isinstance(value, int) or isinstance(value, bool) or not 0 < value < 128 or value == NO_RESULT:
        raise SwapProofConfigError(f"{named} must be a whole number from 1 to 127, other than {NO_RESULT}; "
                                   f"got {value!r}")
    return value


def parse(where: str, raw: dict[object, object]) -> Settings:
    """The settings of a parsed ``.hstack.yaml``, the defaults without the section; ``where`` names the file."""
    if SECTION not in raw:
        return Settings()
    block = raw[SECTION]
    if not isinstance(block, dict):
        raise SwapProofConfigError(f"{where}: `{SECTION}` must be a mapping; got {block!r}")
    unknown = sorted(str(key) for key in block if key not in KEYS)
    if unknown:
        raise SwapProofConfigError(f"{where}: `{SECTION}` has unknown keys {unknown}; allowed: {', '.join(KEYS)}")
    command = block.get("test_command", list(DEFAULT_TEST_COMMAND))
    if not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
        raise SwapProofConfigError(f"{where}: `{SECTION}.test_command` must be a non-empty list of non-empty strings "
                                   f"(for example `[npx, vitest, run]`); got {command!r}")
    status = red_exit(block.get("red_exit", DEFAULT_RED_EXIT), f"{where}: `{SECTION}.red_exit`")
    return Settings(tuple(command), status)


def load(root: Path) -> Settings:
    """The settings of the checkout at ``root``; the defaults where it has no ``.hstack.yaml``."""
    path = root / CONFIG
    if not path.is_file():
        return Settings()
    try:
        import yaml
    except ImportError as exc:
        raise SwapProofConfigError(f"{path}: this Python cannot read YAML (pip install PyYAML): {exc}") from exc
    try:
        raw: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SwapProofConfigError(f"{path}: cannot be read: {exc}") from exc
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise SwapProofConfigError(f"{path}: is not YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise SwapProofConfigError(f"{path}: is not a mapping")
    return parse(str(path), raw)
