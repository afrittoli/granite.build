#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The source of a catalogue release: the git repo it was cut from.

A release record names its source in canonical form, and the server's signers
and approvers may be limited to sources.  The canonical form is:

* a remote repo: ``https://host/owner/repo`` (no ``.git``, userinfo, port or
  ``@ref``), whatever scheme it was written with;
* a local repo: ``file:///abs/path`` without a trailing ``.git``.

A leading ``git+`` (pip's VCS prefix, used by ``catalogues:`` pins) is
stripped first.
"""

from __future__ import annotations

import os

from gbcommon.uri.repo_identity import normalize_repo_uri, repo_identity


def canonical_source(uri: str) -> str:
    """Return the canonical source URI of a git repo URI.

    Args:
        uri: The repo URI, e.g. ``git+https://host/o/r.git``,
            ``git@host:o/r.git`` or ``git+file:///srv/repos/acme.git``.

    Returns:
        ``https://host/owner/repo`` for a remote repo, ``file:///abs/path``
        (without ``.git``) for a local one.

    Raises:
        ValueError: If ``uri`` is empty or does not name a host/owner/repo
            or a local path.
    """
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("source must be a non-empty git URI")
    text = uri.strip()
    if text.startswith("git+"):
        text = text[len("git+") :]
    ident = repo_identity(text)
    if ident[0] == "file":
        path = ident[1]
        if path.endswith(".git"):
            path = path[: -len(".git")]
        path = path.rstrip("/")
        if not path:
            raise ValueError(f"not a repo URI: {uri!r}")
        return f"file://{os.path.abspath(path)}"
    return normalize_repo_uri(text)


def same_source(a: str, b: str) -> bool:
    """Return whether two URIs name the same source repo.

    Both are canonicalised first; remote owner and repo compare without
    case, local paths with case.  A URI that cannot be canonicalised names
    no source and matches nothing.
    """
    try:
        return repo_identity(canonical_source(a)) == repo_identity(canonical_source(b))
    except ValueError:
        return False
