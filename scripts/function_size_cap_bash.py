"""Bash itself as the shell parser of the code-size metric (hstack#1489).

``scripts/function_size_cap_shell.py`` measures shell functions in bash's OWN
rendering of a file: the file is defined — never run — as the body of a
wrapper function, and ``declare -f`` prints the parse. This module owns every
call into bash; it never executes a line of the measured code:

* **Syntax first, without running.** :func:`check` runs ``bash -n``, which
  must exit 0 and print nothing (a here-document closed by end-of-file only
  warns, and is refused). A text bash accepts standalone has balanced
  command-position braces, so the wrapper's closing ``}`` is the one that
  closes it: the text cannot end the wrapper early and run what follows.
* **Define only.** :func:`render` evaluates ``WRAPPER() { <text> }`` — one
  command, the definition — and prints it with ``declare -f``; then the same
  definition nested inside ``OUTER() { … }``, for the second rendering.
* **Identity.** :func:`identity` is ``bash --version`` plus the locale: the
  interpreter half of a stored shell measurement's key.

Bash >= 5.2 is REQUIRED (:data:`MIN_BASH`): from 5.2 bash parses the inside of
``$(…)`` when it reads it, so a function defined there appears in the
rendering; bash 3.2 (macOS ``/bin/bash``) keeps it as opaque text, which would
hide it from the gate. The interpreter is ``$HSTACK_SIZE_GATE_BASH`` when set,
else the first ``bash`` on ``PATH``; anything older fails loudly.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

MIN_BASH = (5, 2)
BASH_ENV_KNOB = "HSTACK_SIZE_GATE_BASH"
WRAPPER = "__hstack_size_gate"
OUTER = "__hstack_size_gate_outer"
#: ``$1`` is a directory holding ``<n>.src`` for n = 0..$2-1; writes ``<n>.a``
#: (``declare -f`` of the text as WRAPPER's body), ``<n>.b`` (the same nested
#: inside OUTER), or ``<n>.err`` (bash's message). The caller has already
#: ``bash -n``-checked every text, which is what makes each ``eval``
#: define-only. The leading ``:`` keeps the body non-empty, so an empty or
#: comments-only file still defines. Files, not pipes or ``$(…)``: ``read`` takes a pipe one byte at
#: a time and every ``$(…)`` forks, which made one tree take ~20 s.
_DRIVER = f"""
define() {{
  eval "$1" 2>"$2" && [[ ! -s $2 ]]
}}
for (( n = 0; n < $2; n++ )); do
  file="$1/$n"
  IFS= read -r -d '' src < "$file.src"
  inner="{WRAPPER}() {{
:
$src
}}"
  define "$inner" "$file.err" || continue
  define "{OUTER}() {{
$inner
}}" "$file.err" || continue
  declare -f {WRAPPER} > "$file.a"
  declare -f {OUTER} > "$file.b"
  unset -f {WRAPPER} {OUTER}
done
"""


def _env() -> dict[str, str]:
    """The caller's environment minus ``BASH_ENV`` / ``ENV``, which a non-interactive bash would source."""
    return {key: value for key, value in os.environ.items() if key not in ("BASH_ENV", "ENV")}


class BashUnavailable(RuntimeError):
    """No bash new enough to parse shell for the size gate. Never read as "no shell functions"."""


def _version(bash: str) -> tuple[int, int]:
    probe = 'printf "%s %s" "${BASH_VERSINFO[0]}" "${BASH_VERSINFO[1]}"'
    argv = [bash, "--noprofile", "--norc", "-c", probe]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, check=False, env=_env())
    except OSError as error:
        raise BashUnavailable(f"full-tree size gate: cannot run {bash} to parse shell functions: {error}") from error
    fields = done.stdout.split()
    if done.returncode != 0 or len(fields) != 2 or not all(field.isdigit() for field in fields):
        raise BashUnavailable(f"{bash} did not report its version (exit {done.returncode}): {done.stderr.strip()}")
    return int(fields[0]), int(fields[1])


def resolve_bash() -> str:
    """The bash the gate parses with, verified >= :data:`MIN_BASH`; raises :class:`BashUnavailable`."""
    configured = os.environ.get(BASH_ENV_KNOB)
    bash = configured or shutil.which("bash")
    source = f"${BASH_ENV_KNOB}" if configured else "the first bash on PATH"
    if bash is None:
        raise BashUnavailable("full-tree size gate: no bash on PATH to parse shell functions with")
    found = _version(bash)
    if found < MIN_BASH:
        raise BashUnavailable(
            f"full-tree size gate: shell functions are measured by bash's own parser, which needs bash >= "
            f"{MIN_BASH[0]}.{MIN_BASH[1]} (older bash keeps the inside of $(…) as text, hiding functions "
            f"defined there); {source} is {bash}, bash {found[0]}.{found[1]}. Install a newer bash "
            f"(macOS: brew install bash) ahead of it on PATH, or set {BASH_ENV_KNOB}=/path/to/bash."
        )
    return bash


#: Locale variables bash reads when it decodes or prints multibyte text.
_LOCALE = ("LC_ALL", "LC_CTYPE", "LANG")


def identity(bash: str) -> str:
    """What a shell measurement depends on besides the text and this code: ``bash --version`` and the locale.

    Part of the key a stored shell measurement is found under (``function_size_cap_cache``), so a
    runner whose bash changes measures every shell file again. Raises :class:`BashUnavailable`.
    """
    try:
        done = subprocess.run([bash, "--version"], capture_output=True, text=True, check=False, env=_env())
    except OSError as error:
        raise BashUnavailable(f"full-tree size gate: cannot run {bash} --version: {error}") from error
    if done.returncode != 0 or not done.stdout.strip():
        raise BashUnavailable(f"{bash} --version printed no version (exit {done.returncode}): {done.stderr.strip()}")
    locale = " ".join(f"{name}={os.environ.get(name, '')}" for name in _LOCALE)
    return f"{done.stdout.strip()}\n{locale}"


def _syntax(bash: str, text: str) -> str | None:
    """``None`` when ``bash -n`` accepts ``text`` silently, else bash's message."""
    argv = [bash, "--noprofile", "--norc", "-O", "extglob", "-n"]
    done = subprocess.run(argv, input=text, capture_output=True, text=True, check=False, env=_env())
    if done.returncode == 0 and not done.stderr:
        return None
    return done.stderr.strip() or f"bash -n exited {done.returncode}"


def check(bash: str, texts: Iterable[str]) -> dict[str, str | None]:
    """``bash -n`` verdict per distinct text (``None`` = one complete program), checked in parallel."""
    unique = list(dict.fromkeys(texts))
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
        verdicts = list(pool.map(lambda text: _syntax(bash, text), unique))
    return dict(zip(unique, verdicts, strict=True))


def _read(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="replace")


def _collect(directory: Path, count: int) -> list[tuple[str, str] | str]:
    """Per text: ``(flat, nested)`` renderings, or bash's message; a missing result fails loudly."""
    results: list[tuple[str, str] | str] = []
    for index in range(count):
        flat, nested, error = (directory / f"{index}.{suffix}" for suffix in ("a", "b", "err"))
        if flat.is_file() and nested.is_file():
            results.append((_read(flat).rstrip("\n"), _read(nested).rstrip("\n")))
        elif error.is_file() and error.stat().st_size:
            results.append(_read(error).strip())
        else:
            raise BashUnavailable(f"bash rendering driver left no result for text {index} in {directory}")
    return results


def render(bash: str, texts: list[str]) -> dict[str, tuple[str, str] | str]:
    """``text -> (flat, nested)`` renderings or bash's message; each text must already pass :func:`check`."""
    unique = list(dict.fromkeys(texts))
    if not unique:
        return {}
    with tempfile.TemporaryDirectory(prefix="hstack-size-gate-") as scratch:
        directory = Path(scratch)
        for index, text in enumerate(unique):
            (directory / f"{index}.src").write_bytes(text.encode("utf-8"))
        argv = [bash, "--noprofile", "--norc", "-O", "extglob", "-c", _DRIVER, "driver", scratch, str(len(unique))]
        done = subprocess.run(argv, capture_output=True, text=True, check=False, env=_env())
        if done.returncode != 0:
            raise BashUnavailable(f"bash rendering driver failed (exit {done.returncode}): {done.stderr.strip()}")
        return dict(zip(unique, _collect(directory, len(unique)), strict=True))
