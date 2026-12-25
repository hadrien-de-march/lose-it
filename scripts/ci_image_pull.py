#!/usr/bin/env python3
"""Pull one container image by digest for a CI job, retrying the one transport fault that is safe to retry.

    python3 scripts/ci_image_pull.py --ref registry.example/owner/name@sha256:<64 hex>

A registry can drop the HTTP stream while the client reads a manifest. The same digest names the same bytes,
so that pull is retried once. Nothing else is: a denial, an absent image or a full disk fails at once with
docker's own words, and there is no fallback to a tag, another registry or a local build. A mutable tag is
refused, because two jobs of one run could then test two images.

Only docker's FINAL diagnostic line decides: a denial that happens to be followed by an unrelated line, or a
dropped connection to another host, is not retried.

``--login`` signs in with the job's token first (``GITHUB_ACTOR`` and ``GITHUB_TOKEN`` unless
``--username-env`` / ``--password-env`` name others). The credentials go to a private ``DOCKER_CONFIG``
deleted on exit, so a job token never lands in a long-lived runner's home.

Exit codes: 0 the digest is present locally; 1 the pull failed; 2 a refused argument or a missing credential.

Guard test: tests/test_ci_image_pull.py
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time

ATTEMPTS = 2
_DIGEST_REF = re.compile(r"(?P<registry>[a-z0-9.-]+(?::[0-9]+)?)/[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}")


class PullError(Exception):
    """The image is not available; the message names it and quotes docker."""


def registry_of(ref: str) -> str:
    """The registry host of a digest reference; anything else raises ``ValueError``."""
    match = _DIGEST_REF.fullmatch(ref)
    if match is None or not ("." in match["registry"] or ":" in match["registry"] or match["registry"] == "localhost"):
        raise ValueError(f"{ref!r} is not <registry>/<name>@sha256:<64 hex>: an image is pulled by digest, with its "
                         "registry written out, never by tag")
    return match["registry"]


def dropped_stream(output: str, registry: str) -> bool:
    """Whether docker's last line says THIS registry closed the connection mid-request."""
    lines = output.strip().splitlines()
    last = lines[-1].strip() if lines else ""
    return "failed to do request: " in last and f"https://{registry}/" in last and last.endswith(": EOF")


def _docker(env: dict[str, str], *args: str, stdin: str | None = None) -> tuple[int, str]:
    done = subprocess.run(["docker", *args], input=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          check=False, env=env)
    return done.returncode, done.stdout


def login(registry: str, env: dict[str, str], username_env: str, password_env: str) -> None:
    """Sign in to ``registry`` in the private config ``env`` carries; a missing credential raises ``ValueError``."""
    username, password = env.get(username_env, ""), env.get(password_env, "")
    if not username or not password:
        raise ValueError(f"--login at {registry} needs {username_env} and {password_env} in the job's environment")
    code, output = _docker(env, "login", registry, "--username", username, "--password-stdin", stdin=password)
    if code != 0:
        raise PullError(f"docker login {registry} as {username} failed: {output.strip() or 'no docker output'}")


def pull(ref: str, registry: str, env: dict[str, str]) -> None:
    """Pull ``ref``, once more after a dropped stream, and prove it resolves locally."""
    for attempt in range(1, ATTEMPTS + 1):
        code, output = _docker(env, "pull", ref)
        if code == 0:
            break
        if attempt < ATTEMPTS and dropped_stream(output, registry):
            print(f"ci-image-pull: {registry} closed the connection while pulling {ref}; retrying the same digest once",
                  file=sys.stderr)
            continue
        raise PullError(f"docker pull {ref} failed on attempt {attempt}: {output.strip() or 'no docker output'}")
    code, output = _docker(env, "image", "inspect", "--format", "{{.Id}}", ref)
    if code != 0:
        raise PullError(f"docker pull {ref} reported success but the image does not resolve locally: {output.strip()}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pull one container image by digest, retrying a dropped stream once.")
    parser.add_argument("--ref", required=True, help="<registry>/<name>@sha256:<64 hex>")
    parser.add_argument("--login", action="store_true", help="sign in to the registry with the job's token first")
    parser.add_argument("--username-env", default="GITHUB_ACTOR")
    parser.add_argument("--password-env", default="GITHUB_TOKEN")
    args = parser.parse_args(argv)
    started = time.monotonic()
    try:
        registry = registry_of(args.ref)
        with tempfile.TemporaryDirectory(prefix="ci-image-pull-") as private:
            env = dict(os.environ)
            if args.login:
                env["DOCKER_CONFIG"] = private
                login(registry, env, args.username_env, args.password_env)
            pull(args.ref, registry, env)
    except ValueError as exc:
        print(f"ci-image-pull: REFUSED: {exc}", file=sys.stderr)
        return 2
    except (PullError, OSError) as exc:
        print(f"ci-image-pull: FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"ci-image-pull: {args.ref} is present ({time.monotonic() - started:.0f} s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
