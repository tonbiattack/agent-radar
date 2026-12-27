"""Source boundary and secret-file policy."""

from __future__ import annotations

import fnmatch
from pathlib import Path

_SECRET_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    ".npmrc",
    ".pypirc",
)


def is_secret_filename(name: str) -> bool:
    lowered = name.lower()
    return any(fnmatch.fnmatch(lowered, pattern) for pattern in _SECRET_PATTERNS)


def is_within_root(path: Path, root: Path) -> bool:
    try:
        resolved_path = path.resolve(strict=False)
        resolved_root = root.resolve(strict=False)
        return resolved_path == resolved_root or resolved_path.is_relative_to(resolved_root)
    except (OSError, ValueError):
        return False


def is_within(path: Path, root: Path) -> bool:
    return is_within_root(path, root)
