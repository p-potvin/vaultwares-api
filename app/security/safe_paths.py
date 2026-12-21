"""
Path-containment helpers for request-derived file names.

Every path built from user input goes through ``safe_join``: it resolves the
candidate (symlinks included) and refuses anything outside the base directory.
"""
from __future__ import annotations

import os
from pathlib import Path


class UnsafePathError(ValueError):
    """Raised when a request-derived path resolves outside its base directory."""


def safe_join(base: str | os.PathLike[str], *parts: str) -> Path:
    """Joins ``parts`` onto ``base`` and returns the resolved path.

    Raises ``UnsafePathError`` unless the result lies strictly inside ``base``.
    """
    base_real = os.path.realpath(os.fspath(base))
    candidate = os.path.realpath(os.path.join(base_real, *parts))
    if not candidate.startswith(base_real + os.sep):
        raise UnsafePathError("path escapes its base directory")
    return Path(candidate)
