"""The mask every diagnostic goes through before it is cut to length. A credential is masked in the WHOLE text
first: a cut made before the mask can leave half a token in the log.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Final

#: The variables a GitHub credential may sit in (``pin_gh_token`` fills the first).
CREDENTIAL_VARS: Final = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
MASK: Final = "***"


def redact(text: str, env: Mapping[str, str] | None = None) -> str:
    """``text`` with every credential value of ``env`` masked, the longest first so none is masked in part."""
    held = os.environ if env is None else env
    secrets = {held.get(name, "").strip() for name in CREDENTIAL_VARS} - {""}
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, MASK)
    return text


def clip(text: str, limit: int, env: Mapping[str, str] | None = None) -> str:
    """The last ``limit`` characters of ``text``, masked BEFORE the cut; the end of a stderr names the cause."""
    masked = redact(text.strip(), env)
    return masked[-limit:] if limit > 0 else ""
