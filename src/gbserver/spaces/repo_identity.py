#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Scheme-independent identity of a space or base_uris repo URI.

The identity functions live in :mod:`gbcommon.uri.repo_identity` and are
re-exported here; :func:`to_config_uri` is specific to spaces.
"""

import urllib.parse
from typing import Optional

from gbcommon.uri.repo_identity import (
    is_scp_uri,
    normalize_repo_uri,
    repo_identity,
    same_repo,
)

__all__ = [
    "is_scp_uri",
    "normalize_repo_uri",
    "repo_identity",
    "same_repo",
    "to_config_uri",
]


def to_config_uri(source_uri: str, ref: Optional[str]) -> str:
    """The git+ssh config URI a git-backed space resolves to, without GitHub.

    ``https://host/o/r`` + ``gbspace-config`` -> ``git+ssh://host/o/r.git@gbspace-config``,
    matching what GitURI.get_gb_space_config_uri returns after its branch probe.
    Local sources are returned as ``file://``.
    """
    normalized = normalize_repo_uri(source_uri)
    if normalized.startswith("file://"):
        return normalized
    parsed = urllib.parse.urlparse(normalized)
    path = f"{parsed.path}.git" + (f"@{ref}" if ref else "")
    return f"git+ssh://{parsed.netloc}{path}"
