#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The source of a catalogue release: the git repo it was cut from.

A release record names its source in canonical form, and the server's signers
and approvers may be limited to sources.  The canonical form is:

* a remote repo: ``https://host[:port]/owner/repo`` (no ``.git``, userinfo or
  ``@ref``), whatever scheme it was written with.  The whole repository path
  is kept, and a port that is not the default for the written scheme is kept;
* a local repo: ``file:///abs/path`` without a trailing ``.git``.

A leading ``git+`` (pip's VCS prefix, used by ``catalogues:`` pins) is
stripped first.
"""

from __future__ import annotations

import os
import urllib.parse
from typing import Optional, Tuple

_ALLOWED_SCHEMES = frozenset({"https", "http", "ssh", "git", "file"})
_DEFAULT_PORTS = {"https": 443, "http": 80, "ssh": 22, "git": 9418}


def _is_scp_uri(uri: str) -> bool:
    """Whether ``uri`` is git's scp form ``[user@]host:owner/repo``.

    It has no ``scheme://``: a ':' before any '/', followed by a relative path.
    """
    if "://" in uri:
        return False
    head, sep, tail = uri.partition(":")
    return bool(sep and "/" not in head and tail and not tail.startswith("/"))


def _refuse_dot_segments(segments: list[str], uri: str) -> None:
    """Reject ``.`` and ``..`` path segments, which would make a source
    ambiguous (and could escape a scoped prefix once normalised)."""
    if any(segment in (".", "..") for segment in segments):
        raise ValueError(f"source path must not contain '.' or '..': {uri!r}")


def _host_port(host: str, port: Optional[int], scheme: str) -> str:
    """``host[:port]`` for a canonical https URI, dropping default ports."""
    host = host.lower()
    if ":" in host and not host.startswith("["):  # IPv6 literal
        host = f"[{host}]"
    if port is not None and port != _DEFAULT_PORTS.get(scheme):
        return f"{host}:{port}"
    return host


def _remote_source(
    host: str, port: Optional[int], path: str, scheme: str, uri: str
) -> str:
    """Canonical ``https://host[:port]/full/path`` of a remote repo."""
    segments = [segment for segment in path.split("/") if segment]
    _refuse_dot_segments(segments, uri)
    if not host or len(segments) < 2:
        raise ValueError(f"not a host/owner/repo URI: {uri!r}")
    # A pip-style ``@<ref>`` belongs to the last segment (the repo), as does a
    # trailing ``.git``; both are access detail, not part of the source.
    repo = segments[-1].split("@", 1)[0]
    if repo.lower().endswith(".git"):
        repo = repo[: -len(".git")]
    segments[-1] = repo
    while segments and not segments[-1]:
        segments.pop()
    if len(segments) < 2:
        raise ValueError(f"not a host/owner/repo URI: {uri!r}")
    return f"https://{_host_port(host, port, scheme)}/{'/'.join(segments)}"


def _local_path(uri: str) -> str:
    """The local path a ``file:`` URI or bare path names.

    ``netloc + path`` mirrors :func:`gbcommon.uri.repo_identity.repo_identity`,
    so ``file://server/share`` keeps its historical meaning.
    """
    parsed = urllib.parse.urlparse(uri, scheme="file")
    return (parsed.netloc or "") + (parsed.path or "")


def _file_source(path: str, uri: str) -> str:
    """Canonical ``file:///abs/path`` of a local repo."""
    _refuse_dot_segments(path.split("/"), uri)
    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    path = path.rstrip("/")
    if not path:
        raise ValueError(f"not a repo URI: {uri!r}")
    return f"file://{os.path.abspath(path)}"


def is_relative_local_source(uri: str) -> bool:
    """Whether ``uri`` names a local repo through a relative path.

    Remote URIs (http/https/ssh/git, including the scp form) are never local.
    A ``file:`` URI or bare path is relative when its path does not start at
    the filesystem root; such a scope would depend on the server's working
    directory.
    """
    if not isinstance(uri, str):
        return False
    text = uri.strip()
    if text.startswith("git+"):
        text = text[len("git+") :]
    if not text:
        return False
    if "://" in text:
        parsed = urllib.parse.urlparse(text)
        if parsed.scheme.lower() != "file":
            return False
        path = (parsed.netloc or "") + (parsed.path or "")
    elif text.lower().startswith("file:"):
        path = _local_path(text)
    elif _is_scp_uri(text):
        return False
    else:
        path = _local_path(text)
    return not os.path.isabs(path)


def canonical_source(uri: str) -> str:
    """Return the canonical source URI of a git repo URI.

    Args:
        uri: The repo URI, e.g. ``git+https://host/o/r.git``,
            ``git@host:o/r.git`` or ``git+file:///srv/repos/acme.git``.

    Returns:
        ``https://host[:port]/owner/repo`` for a remote repo, keeping the
        full path and a non-default port; ``file:///abs/path`` (without
        ``.git``) for a local one.

    Raises:
        ValueError: If ``uri`` is empty, uses a scheme other than https, http,
            ssh, git or file, has a ``.`` or ``..`` path segment, or does not
            name a host/owner/repo or a local path.
    """
    if not isinstance(uri, str) or not uri.strip():
        raise ValueError("source must be a non-empty git URI")
    text = uri.strip()
    if text.startswith("git+"):
        text = text[len("git+") :]
    if not text:
        raise ValueError("source must be a non-empty git URI")

    # urlparse reads the scp form as a path, so take it apart first.  An
    # explicit file: scheme wins over the scp heuristic (``file:path``).
    if (
        "://" not in text
        and not text.lower().startswith("file:")
        and _is_scp_uri(text)
    ):
        head, _, path = text.partition(":")
        return _remote_source(head.rsplit("@", 1)[-1], None, path, "ssh", uri)

    parsed = urllib.parse.urlparse(text, scheme="file")
    scheme = parsed.scheme.lower()
    if scheme == "file":
        return _file_source(_local_path(text), uri)
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f"unsupported source scheme {parsed.scheme!r}: {uri!r}")
    return _remote_source(
        parsed.hostname or "", parsed.port, parsed.path, scheme, uri
    )


def _comparison_key(canonical: str) -> Tuple[object, ...]:
    """The case-folded identity of a canonical source for :func:`same_source`.

    Remote host and owner/repo compare without case (the rule
    :func:`gbcommon.uri.repo_identity.repo_identity` applies); the rest of the
    path is case-sensitive.  Local paths compare exactly.
    """
    if canonical.startswith("file://"):
        return ("file", canonical)
    parsed = urllib.parse.urlparse(canonical)
    segments = [segment for segment in parsed.path.split("/") if segment]
    folded = tuple(segment.lower() for segment in segments[:2]) + tuple(segments[2:])
    return ("git", (parsed.hostname or "").lower(), parsed.port, folded)


def same_source(a: str, b: str) -> bool:
    """Return whether two URIs name the same source repo.

    Both are canonicalised first; remote host, owner and repo compare without
    case, the rest of a remote path and local paths with case.  A URI that
    cannot be canonicalised names no source and matches nothing.
    """
    try:
        return _comparison_key(canonical_source(a)) == _comparison_key(
            canonical_source(b)
        )
    except ValueError:
        return False
