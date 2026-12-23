#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The on-disk store of fetched catalogue commits, and the git fetches into it.

Layout, for a catalogue uri and a pinned commit::

    <store>/<scope>/<sha256 of uri>/<commit>/                 the tree (no .git)
    <store>/<scope>/<sha256 of uri>/<commit>.meta/<version>.record.json
    <store>/<scope>/<sha256 of uri>/<commit>.meta/<version>.tree.json

and for a PyPI or OCI pin, keyed by its identity uri and pinned digest::

    <store>/<scope>/<sha256 of identity uri>/sha256-<hex>/               the tree
    <store>/<scope>/<sha256 of identity uri>/sha256-<hex>.meta/bundle.json
    <store>/<scope>/<sha256 of identity uri>/sha256-<hex>.meta/<version>.record.json
    <store>/<scope>/<sha256 of identity uri>/sha256-<hex>.meta/<version>.tree.json

A ``record.json`` holds the record-phase result (signature, approval and the
fingerprints of the settings it was verified under).  A ``tree.json`` is
written only after the tree verified against its record, and says which
record it was checked against, so opening the same tree again skips
``verify_tree``.  Name and source checks are never cached.

``scope`` separates who may read a tree: ``shared`` for the trees of public
catalogues (every space), ``space-<hash>`` for the trees a space fetched with
its own credential (that space only).  Nothing is fetched twice within a
scope: a later resolution of the same (uri, commit) reads the store without
touching the network.  Release records are no longer read from the catalogue
repo: they are fetched from the configured record sources
(:func:`fetch_git_record` for the git ones) each time a pin is verified.
"""

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from gbserver.utils.git_auth import (
    GitToken,
    GitTransport,
    get_git_transport,
    git_auth_env,
    service_token,
)
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: ``git+file`` catalogues count as this host for the allowlist.
LOCAL_HOST = "localhost"

#: Hosts a ``git+http`` catalogue pin or mirror location may be fetched from:
#: plain-HTTP git carries no transport security, so it is allowed only where
#: the network is the machine itself.
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

#: A release record's file name: ``<MAJOR.MINOR.PATCH>.json`` at the repo root.
_RECORD_NAME_RE = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+)\.json")

#: A git commit id: 40 hex characters.  Every commit the store fetches or
#: names a path after is validated against this first, so no ``ls-remote``
#: output reaches git argv or a path unvalidated (a 40-character string that
#: is not hex could otherwise be a git option or a ``../`` path escape).
_COMMIT_RE = re.compile(r"[0-9a-fA-F]{40}")


def is_loopback_host(host: str) -> bool:
    """Whether ``host`` is loopback (``git+http`` is allowed only there).

    ``localhost`` is trusted to resolve to a loopback address; production
    should name ``127.0.0.1`` or ``::1`` instead.
    """
    return (host or "").strip().lower() in _LOOPBACK_HOSTS


#: The store scope of a public catalogue's trees: shared by every space.
SHARED_SCOPE = "shared"

_GIT_TIMEOUT_SECONDS = 300


class FetchError(RuntimeError):
    """A pinned commit or its release record could not be fetched."""


class NoRecord(FetchError):
    """A record source holds no record for the pinned version."""


def catalogue_host(uri: str) -> str:
    """The host a git catalogue uri names, lowercased; ``git+file`` is localhost."""
    parsed = urlparse(uri)
    if parsed.scheme == "git+file":
        return LOCAL_HOST
    return (parsed.hostname or "").lower()


def uri_digest(uri: str) -> str:
    """The sha256 of a catalogue uri, hex."""
    return hashlib.sha256(uri.encode("utf-8")).hexdigest()


def fetch_uri(uri: str) -> str:
    """Normalise a channel URI to the ``git+`` form the fetch layer accepts.

    A channel index or an ``accepted_channels`` entry may name a repository
    the human-facing way (``https``, ``http``, ``ssh`` or ``file``); the
    fetch layer's transport policy speaks the pip-style ``git+`` forms, so
    the plain schemes are prefixed here and then checked against the same
    rules (plain-HTTP git stays loopback-only).  Anything else — a ``git+``
    form already, or a scheme the policy refuses — is returned as written,
    for the fetch layer to refuse.

    Args:
        uri: The URI as written in the index or the server config.

    Returns:
        The URI to fetch and key the store by, so every caller of one repo
        agrees on its spelling.
    """
    scheme, separator, rest = uri.partition("://")
    if separator and scheme.lower() in ("https", "http", "ssh", "file"):
        return f"git+{scheme.lower()}://{rest}"
    return uri


def space_scope(space_name: str) -> str:
    """The store scope of a space's privately-fetched catalogue trees.

    ``space-<sha256(space name)[:16]>``, so the dir name holds no space name.
    """
    digest = hashlib.sha256((space_name or "").encode("utf-8")).hexdigest()
    return f"space-{digest[:16]}"


def _allowed_protocols(args: List[str]) -> str:
    """The git protocols a command may use: ``http`` only for a loopback URL.

    The one URL a fetch or ls-remote names is in ``args``; without the limit
    git would also follow a plain-HTTP ``http::`` redirect, so HTTP stays off
    unless the URL being fetched is loopback.
    """
    for arg in args:
        if "://" in arg:
            host = (urlparse(arg).hostname or "").lower()
            if is_loopback_host(host):
                return "file:https:ssh:http"
            return "file:https:ssh"
    return "file:https:ssh"


def _run_git(args: List[str], cwd: Path, env: Mapping[str, str]) -> bytes:
    full_env = {
        **os.environ,
        # Never prompt, never read a user's or the system's git config (a
        # url.*.insteadOf there could rewrite a loopback URL to a remote
        # host), only the transports we use.  Credentials still work: they
        # travel in the GIT_CONFIG_KEY_n/VALUE_n env entries, which git
        # reads regardless of the config files being off.
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": _allowed_protocols(args),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        **env,
    }
    # An allowed host must not redirect git to a disallowed one: no
    # http.followRedirects.  Append to any GIT_CONFIG_* already set (a
    # credential's extraHeader) rather than replace it.
    try:
        config_count = int(full_env.get("GIT_CONFIG_COUNT", "0") or "0")
    except ValueError:
        config_count = 0
    full_env.update(
        {
            "GIT_CONFIG_COUNT": str(config_count + 1),
            f"GIT_CONFIG_KEY_{config_count}": "http.followRedirects",
            f"GIT_CONFIG_VALUE_{config_count}": "false",
        }
    )
    try:
        done = subprocess.run(  # noqa: S603
            ["git", *args],
            cwd=cwd,
            env=full_env,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise FetchError(f"git {args[0]} failed: {exc}") from exc
    if done.returncode != 0:
        # stderr never holds the credential: it travels in the environment.
        message = done.stderr.decode("utf-8", "replace").strip().splitlines()
        # Git explains a failure in a "fatal:" line and may add advice after it.
        fatal = [line for line in message if line.startswith(("fatal:", "ERROR:"))]
        detail = (fatal or message[-1:] or [str(done.returncode)])[0]
        raise FetchError(f"git {args[0]} failed: {detail}")
    return done.stdout


def _fetch_urls(
    uri: str, credential: Optional[GitToken] = None, anonymous: bool = False
) -> List[Tuple]:
    """``(label, url, env)`` attempts, in order, to fetch from ``uri``.

    A public repo (``credential`` None) is fetched with the service
    token for its host, else anonymously; a space's secrets are never used
    for it.  A private repo passes the token of its ``credential``
    secret: only that token is tried, never the service token, a host-wide
    secret or anonymous.  With ``anonymous``, only one anonymous https
    attempt is made: no service token, no secret,
    no ssh key and no credential helper.

    Args:
        uri: The catalogue or records repo uri.
        credential: The token of a private catalogue's credential secret.
        anonymous: Use no credential of the server or the space at all.
    """
    parsed = urlparse(uri)
    path = parsed.path
    if parsed.scheme == "git+file":
        return [("file", "file://" + path, {})]
    host = parsed.hostname or ""
    # urlparse strips the brackets of an IPv6 host; a URL netloc needs them.
    bracketed = f"[{host}]" if ":" in host else host
    netloc = bracketed + (f":{parsed.port}" if parsed.port else "")
    https_url = f"https://{netloc}{path}"
    attempts: List[Tuple] = []
    if anonymous:
        if parsed.scheme not in ("git+https", "git+ssh"):
            raise FetchError(f"unsupported catalogue uri scheme {parsed.scheme!r}")
        # Anonymous: no credential env at all.  _run_git keeps every fetch
        # off the user's and the system's git config, so no credential
        # helper or insteadOf rewrite applies here either.
        return [("anonymous", https_url, {})]

    def remote_attempts(url: str) -> None:
        if credential is not None:
            tokens: List[Optional[GitToken]] = [credential]
        else:
            service = service_token(host)
            tokens = ([service] if service else []) + [None]
        for token in tokens:
            attempts.append(
                (
                    token.label if token else "anonymous",
                    url,
                    git_auth_env(host, token.token if token else None),
                )
            )

    if parsed.scheme == "git+https":
        remote_attempts(https_url)
    elif parsed.scheme == "git+http":
        # Plain-HTTP git is allowed only on loopback hosts (an internal git
        # host of a demo or an air-gapped deployment): anywhere else it would
        # fetch the catalogue, and any token, in the clear.
        if not is_loopback_host(host):
            raise FetchError("git+http is allowed only for loopback hosts")
        remote_attempts(f"http://{netloc}{path}")
    elif parsed.scheme == "git+ssh":
        transport = get_git_transport()
        user = parsed.username or "git"
        if transport != GitTransport.HTTPS:
            port = f":{parsed.port}" if parsed.port else ""
            attempts.append(("ssh", f"ssh://{user}@{host}{port}{path}", {}))
        if transport != GitTransport.SSH:
            remote_attempts(https_url)
    else:
        raise FetchError(f"unsupported catalogue uri scheme {parsed.scheme!r}")
    return attempts


def fetch_git_files(uri: str, paths: Sequence[str]) -> List[bytes]:
    """Read ``paths`` at the tip of the default branch of a git repo.

    A depth-1 fetch of ``HEAD``, with the same URL handling as a catalogue
    fetch and the public credential rule: the service token for the host,
    else anonymous.  A catalogue's ``credential`` never applies here.

    Args:
        uri: The repo uri (``git+https``, ``git+ssh``, ``git+file`` or ``git+http`` on
            loopback hosts only).
        paths: Paths of files inside the repo.

    Returns:
        The bytes of each file, in the order of ``paths``.

    Raises:
        NoRecord: If the repo's tip does not hold one of ``paths``; the
            message names the first missing path.
        FetchError: If the repo cannot be fetched.
    """
    work = Path(tempfile.mkdtemp(prefix="gb-records-"))
    try:
        errors: List[str] = []
        for label, url, env in _fetch_urls(uri):
            try:
                _run_git(["init", "-q", "."], work, {})
                _run_git(
                    ["fetch", "-q", "--depth", "1", "--no-tags", url, "HEAD"],
                    work,
                    env,
                )
            except FetchError as exc:
                errors.append(f"{label}: {exc}")
                shutil.rmtree(work, ignore_errors=True)
                work.mkdir()
                continue
            contents: List[bytes] = []
            for path in paths:
                try:
                    contents.append(_run_git(["show", f"FETCH_HEAD:{path}"], work, {}))
                except FetchError as exc:
                    raise NoRecord(f"no {path} at the tip of {uri}") from exc
            return contents
        raise FetchError("; ".join(errors) or f"cannot fetch {uri}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def fetch_git_record(uri: str, path: str, version: str) -> Tuple[bytes, str]:
    """Fetch ``(record json, signature)`` for ``version`` from a records repo.

    The repo holds only release records; both files are read at the tip of its
    default branch with :func:`fetch_git_files`.

    Args:
        uri: The records repo uri (``git+https``, ``git+ssh``, ``git+file`` or ``git+http`` on
            loopback hosts only).
        path: The directory holding the records inside the repo ("" for root).
        version: The pinned version.

    Returns:
        The record's JSON bytes and its base64 signature text.

    Raises:
        NoRecord: If the repo's tip holds no record for ``version``.
        FetchError: If the repo cannot be fetched.
    """
    prefix = f"{path.strip('/')}/" if path.strip("/") else ""
    try:
        blob, signature = fetch_git_files(
            uri, [f"{prefix}{version}.json", f"{prefix}{version}.sig"]
        )
    except NoRecord as exc:
        raise NoRecord(f"no record {prefix}{version}.json at the tip of {uri}") from exc
    # Undecodable bytes become U+FFFD, so the signature check refuses them as
    # a verification failure of this source.
    return blob, signature.decode("utf-8", errors="replace")


def _version_key(version: str) -> Tuple[int, int, int]:
    """The sort key of a ``MAJOR.MINOR.PATCH`` version."""
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def list_git_records(uri: str) -> List[str]:
    """List the release record versions a records repo holds at its tip.

    The repo is read exactly as :func:`fetch_git_record` reads it: a depth-1
    fetch of the default branch's tip, through the same URL and credential
    attempts.  Only root-level ``<MAJOR.MINOR.PATCH>`` names with both a
    ``.json`` record and a ``.sig`` signature count.

    Args:
        uri: The records repo uri (``git+https``, ``git+ssh``, ``git+file`` or
            ``git+http`` on loopback hosts only).

    Returns:
        The versions, in ascending semantic-version order.

    Raises:
        FetchError: If the repo cannot be fetched.
    """
    work = Path(tempfile.mkdtemp(prefix="gb-records-"))
    try:
        errors: List[str] = []
        for label, url, env in _fetch_urls(uri):
            try:
                _run_git(["init", "-q", "."], work, {})
                _run_git(
                    ["fetch", "-q", "--depth", "1", "--no-tags", url, "HEAD"],
                    work,
                    env,
                )
                listing = _run_git(["ls-tree", "--name-only", "FETCH_HEAD"], work, {})
            except FetchError as exc:
                errors.append(f"{label}: {exc}")
                shutil.rmtree(work, ignore_errors=True)
                work.mkdir()
                continue
            names = set(listing.decode("utf-8", "replace").splitlines())
            versions = []
            for name in names:
                match = _RECORD_NAME_RE.fullmatch(name)
                if match and f"{match.group(1)}.sig" in names:
                    versions.append(match.group(1))
            return sorted(versions, key=_version_key)
        raise FetchError("; ".join(errors) or f"cannot fetch {uri}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def resolve_head(
    uri: str,
    credential: Optional[GitToken] = None,
    anonymous: bool = False,
) -> str:
    """The commit at the tip of the default branch of the repo at ``uri``.

    Read with ``git ls-remote``, through the same URL and credential
    attempts as :meth:`CatalogueStore.fetch`.

    Args:
        uri: The repo uri (``git+https``, ``git+ssh``, ``git+file`` or ``git+http`` on
            loopback hosts only).
        credential: As for :meth:`CatalogueStore.fetch`.
        anonymous: As for :meth:`CatalogueStore.fetch`.

    Returns:
        The head commit, 40 lowercase hex.

    Raises:
        FetchError: If the repo cannot be reached.
    """
    work = Path(tempfile.mkdtemp(prefix="gb-records-"))
    try:
        errors: List[str] = []
        for label, url, env in _fetch_urls(uri, credential, anonymous):
            try:
                out = _run_git(["ls-remote", "--", url, "HEAD"], work, env)
            except FetchError as exc:
                errors.append(f"{label}: {exc}")
                continue
            for line in out.decode("utf-8", "replace").splitlines():
                commit, _, name = line.partition("\t")
                if name.strip() != "HEAD":
                    continue
                # The repo is fetched before any signature is verified, so
                # its ls-remote output is untrusted: a head that is not a
                # commit id (a git option or a path escape, 40 characters
                # long) is refused, never returned.
                if not _COMMIT_RE.fullmatch(commit):
                    raise FetchError(
                        f"the head of {uri} is not a commit id: {commit!r}"
                    )
                return commit.lower()
            raise FetchError(f"no HEAD at {uri}")
        raise FetchError("; ".join(errors) or f"cannot reach {uri}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def list_git_tags(
    uri: str,
    credential: Optional[GitToken] = None,
    anonymous: bool = False,
) -> List[str]:
    """List the tag names of the repo at ``uri`` (``--refs``, so no peeled).

    Read with ``git ls-remote``, through the same URL and credential
    attempts as :meth:`CatalogueStore.fetch`.

    Args:
        uri: The repo uri (``git+https``, ``git+ssh``, ``git+file`` or ``git+http`` on
            loopback hosts only).
        credential: As for :meth:`CatalogueStore.fetch`.
        anonymous: As for :meth:`CatalogueStore.fetch`.

    Returns:
        The tag names, sorted.

    Raises:
        FetchError: If the repo cannot be reached.
    """
    work = Path(tempfile.mkdtemp(prefix="gb-records-"))
    try:
        errors: List[str] = []
        for label, url, env in _fetch_urls(uri, credential, anonymous):
            try:
                out = _run_git(["ls-remote", "--tags", "--refs", url], work, env)
            except FetchError as exc:
                errors.append(f"{label}: {exc}")
                continue
            names = []
            for line in out.decode("utf-8", "replace").splitlines():
                _commit, _, name = line.partition("\t")
                name = name.strip()
                if name.startswith("refs/tags/"):
                    names.append(name[len("refs/tags/") :])
            return sorted(names)
        raise FetchError("; ".join(errors) or f"cannot reach {uri}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def fetch_commit_tree(uri: str, commit: str, target: Path) -> None:
    """Fetch the tree of ``commit`` of the repo at ``uri`` into ``target``.

    The same fetch as :meth:`CatalogueStore.fetch`, but the tree lands where
    the caller wants it (a channel cache directory, say) instead of the
    store's own layout.  Nothing is fetched twice: an existing ``target``
    wins.

    Args:
        uri: The repo uri (``git+https``, ``git+ssh``, ``git+file`` or ``git+http`` on
            loopback hosts only).
        commit: The commit whose tree is fetched.
        target: The directory the tree is installed in.

    Raises:
        FetchError: If the commit cannot be fetched.
    """
    target = Path(target)
    if target.is_dir():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=target.parent, prefix=".fetch-"))
    try:
        errors: List[str] = []
        for label, url, env in _fetch_urls(uri):
            try:
                CatalogueStore._fetch_from(url, env, work, commit)
            except FetchError as exc:
                errors.append(f"{label}: {exc}")
                shutil.rmtree(work, ignore_errors=True)
                work.mkdir()
                continue
            shutil.rmtree(work / ".git", ignore_errors=True)
            try:
                os.rename(work, target)
            except OSError:
                # Another process installed the same tree first: keep theirs.
                if not target.is_dir():
                    raise
            return
        raise FetchError("; ".join(errors) or "no way to fetch")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def bundle_key(digest: str) -> str:
    """The store key of a pinned digest: ``sha256:<hex>`` -> ``sha256-<hex>``."""
    return digest.replace(":", "-", 1)


class CatalogueStore:
    """Fetched catalogue commits, kept by (scope, uri, commit)."""

    def __init__(self, root: Path) -> None:
        """Create the store at ``root`` (made on first use)."""
        self.root = Path(root)

    def _base(self, uri: str, scope: str = SHARED_SCOPE) -> Path:
        return self.root / scope / uri_digest(uri)

    def tree_dir(self, uri: str, commit: str, scope: str = SHARED_SCOPE) -> Path:
        """The directory holding the tree of ``commit`` under ``scope``."""
        return self._base(uri, scope) / commit

    def meta_dir(self, uri: str, commit: str, scope: str = SHARED_SCOPE) -> Path:
        """The directory holding records and verification results of ``commit``."""
        return self._base(uri, scope) / f"{commit}.meta"

    def has_tree(self, uri: str, commit: str, scope: str = SHARED_SCOPE) -> bool:
        """Whether the tree of ``commit`` is in the store under ``scope``."""
        return self.tree_dir(uri, commit, scope).is_dir()

    def read_record(
        self, uri: str, commit: str, version: str, scope: str = SHARED_SCOPE
    ) -> Optional[Dict]:
        """The stored record-phase result of ``version`` under ``scope``, or None."""
        try:
            data = json.loads(
                (
                    self.meta_dir(uri, commit, scope) / f"{version}.record.json"
                ).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def write_record(
        self,
        uri: str,
        commit: str,
        version: str,
        result: Dict,
        scope: str = SHARED_SCOPE,
    ) -> None:
        """Keep a record-phase result next to the tree (atomically)."""
        meta = self.meta_dir(uri, commit, scope)
        meta.mkdir(parents=True, exist_ok=True)
        self._atomic_write(meta / f"{version}.record.json", json.dumps(result).encode())

    def read_tree(
        self, uri: str, commit: str, version: str, scope: str = SHARED_SCOPE
    ) -> Optional[Dict]:
        """The stored tree-phase result of ``version`` under ``scope``, or None."""
        try:
            data = json.loads(
                (self.meta_dir(uri, commit, scope) / f"{version}.tree.json").read_text(
                    encoding="utf-8"
                )
            )
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def write_tree(
        self,
        uri: str,
        commit: str,
        version: str,
        result: Dict,
        scope: str = SHARED_SCOPE,
    ) -> None:
        """Keep a tree-phase result, written only after ``verify_tree`` passed."""
        meta = self.meta_dir(uri, commit, scope)
        meta.mkdir(parents=True, exist_ok=True)
        self._atomic_write(meta / f"{version}.tree.json", json.dumps(result).encode())

    def read_bundle(
        self, uri: str, key: str, scope: str = SHARED_SCOPE
    ) -> Optional[Dict]:
        """The stored release of a PyPI or OCI pin, or None.

        Args:
            uri: The pin's identity uri.
            key: :func:`bundle_key` of the pinned digest.
            scope: The store scope.

        Returns:
            None unless both the tree and its ``bundle.json`` are stored;
            else ``record_json`` (the exact bytes the bundle carried, ``b""``
            when it carried none), ``signature`` and ``record_source``.
        """
        if not self.has_tree(uri, key, scope):
            return None
        try:
            data = json.loads(
                (self.meta_dir(uri, key, scope) / "bundle.json").read_text(
                    encoding="utf-8"
                )
            )
            return {
                "record_json": base64.b64decode(data["record_json"], validate=True),
                "signature": str(data["signature"]),
                "record_source": str(data["record_source"]),
            }
        except (OSError, ValueError, KeyError, TypeError, binascii.Error):
            return None

    def write_bundle(
        self,
        uri: str,
        key: str,
        record_json: bytes,
        signature: str,
        record_source: str,
        scope: str = SHARED_SCOPE,
    ) -> None:
        """Keep the record a PyPI or OCI bundle carried (atomically).

        Args:
            uri: The pin's identity uri.
            key: :func:`bundle_key` of the pinned digest.
            record_json: The exact record bytes the bundle carried (``b""``
                for a tree-only OCI artifact).
            signature: Their base64 signature (``""`` when none).
            record_source: A description of where the record came from.
            scope: The store scope.
        """
        meta = self.meta_dir(uri, key, scope)
        meta.mkdir(parents=True, exist_ok=True)
        data = {
            "record_json": base64.b64encode(bytes(record_json)).decode("ascii"),
            "signature": signature,
            "record_source": record_source,
        }
        self._atomic_write(meta / "bundle.json", json.dumps(data).encode("utf-8"))

    def install_tree(
        self, uri: str, key: str, tree: Path, scope: str = SHARED_SCOPE
    ) -> Path:
        """Copy a fetched tree into the store under ``key``, unless present.

        The copy is made next to its final place and renamed into it, so a
        reader never sees a partial tree; when another process installed the
        same key first, theirs is kept.

        Args:
            uri: The pin's identity uri.
            key: :func:`bundle_key` of the pinned digest.
            tree: The fetched tree (not changed).
            scope: The store scope.

        Returns:
            The installed tree's directory.
        """
        target = self.tree_dir(uri, key, scope)
        if target.is_dir():
            return target
        base = self._base(uri, scope)
        base.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(dir=base, prefix=".install-"))
        try:
            staged = work / "tree"
            shutil.copytree(tree, staged, symlinks=True)
            try:
                os.rename(staged, target)
            except OSError:
                if not target.is_dir():
                    raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return target

    def replace_tree(
        self, uri: str, key: str, tree: Path, scope: str = SHARED_SCOPE
    ) -> Path:
        """Copy ``tree`` into the store under ``key``, replacing what is there.

        The replacement is staged next to its final place; the tree it
        replaces is renamed aside before the new one is renamed in and
        deleted after, so a reader sees the old tree or the new one, never a
        partial one.  A caller replaces a stored tree that no longer
        verifies with one that does.

        Args:
            uri: The uri the tree is stored under.
            key: The store key of the tree.
            tree: the fetched tree (not changed).
            scope: The store scope.

        Returns:
            The installed tree's directory.
        """
        target = self.tree_dir(uri, key, scope)
        base = self._base(uri, scope)
        base.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(dir=base, prefix=".install-"))
        try:
            staged = work / "tree"
            shutil.copytree(tree, staged, symlinks=True)
            stale: Optional[Path] = None
            if target.is_dir():
                stale = work / "stale"
                try:
                    os.rename(target, stale)
                except OSError:
                    # Another process replaced it first: keep theirs.
                    stale = None
            try:
                os.rename(staged, target)
            except OSError:
                if not target.is_dir():
                    raise
            if stale is not None:
                shutil.rmtree(stale, ignore_errors=True)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return target

    @staticmethod
    def _atomic_write(target: Path, data: bytes) -> None:
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def fetch(
        self,
        uri: str,
        commit: str,
        scope: str = SHARED_SCOPE,
        credential: Optional[GitToken] = None,
        anonymous: bool = False,
        locations: Optional[Sequence[str]] = None,
    ) -> None:
        """Fetch the tree of ``commit`` if it is missing under ``scope``.

        The tree is a shallow fetch of exactly ``commit``; release records are
        not part of the catalogue repo and are fetched from the configured
        record sources instead.

        Args:
            uri: The catalogue uri (``git+https``, ``git+ssh``, ``git+file`` or ``git+http`` on
            loopback hosts only).
            commit: The pinned commit.
            scope: The store scope (``shared``, or a space's own scope).
            credential: The token of a private catalogue's credential secret;
                None for the public rule (service token, then anonymous).
            anonymous: Fetch with no credential at all (see :func:`_fetch_urls`).
            locations: Mirror locations to fetch from, in order, instead of
                ``uri`` itself: the tree is still stored under ``uri``, and
                each location is fetched with the public rule for its own
                host (a mirror is never a private pin).  None means fetch
                from ``uri``.

        Raises:
            FetchError: If the commit cannot be fetched.
        """
        if self.has_tree(uri, commit, scope):
            return
        base = self._base(uri, scope)
        base.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(dir=base, prefix=".fetch-"))
        try:
            errors = []
            sources = [uri] if locations is None else locations
            # A mirror location never uses a space secret: only the public
            # rule (its own host's service token, else anonymous).
            token = credential if locations is None else None
            for source in sources:
                for label, url, env in _fetch_urls(source, token, anonymous):
                    try:
                        self._fetch_from(url, env, work, commit)
                    except FetchError as exc:
                        errors.append(f"{label}: {exc}")
                        shutil.rmtree(work, ignore_errors=True)
                        work.mkdir()
                        continue
                    self._install(uri, commit, work, scope)
                    return
            raise FetchError("; ".join(errors) or "no way to fetch")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def resolve_branch(
        self,
        uri: str,
        branch: str,
        credential: Optional[GitToken] = None,
        anonymous: bool = False,
    ) -> str:
        """The commit at the head of ``branch`` of the catalogue at ``uri``.

        Read with ``git ls-remote``, through the same URL and credential
        attempts as :meth:`fetch`.

        Args:
            uri: The catalogue uri (``git+https``, ``git+ssh``, ``git+file`` or ``git+http`` on
            loopback hosts only).
            branch: The branch name.
            credential: As for :meth:`fetch`.
            anonymous: As for :meth:`fetch`.

        Returns:
            The head commit, 40 lowercase hex.

        Raises:
            FetchError: If the repo cannot be reached or has no such branch.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        ref = f"refs/heads/{branch}"
        errors = []
        for label, url, env in _fetch_urls(uri, credential, anonymous):
            try:
                out = _run_git(["ls-remote", "--", url, ref], self.root, env)
            except FetchError as exc:
                errors.append(f"{label}: {exc}")
                continue
            for line in out.decode("utf-8", "replace").splitlines():
                commit, _, name = line.partition("\t")
                if name.strip() != ref:
                    continue
                if not _COMMIT_RE.fullmatch(commit):
                    raise FetchError(
                        f"the head of {branch!r} at {uri} is not a commit "
                        f"id: {commit!r}"
                    )
                return commit.lower()
            raise FetchError(f"no branch {branch!r} at {uri}")
        raise FetchError("; ".join(errors) or "no way to reach the catalogue")

    @staticmethod
    def _fetch_from(url: str, env: Mapping[str, str], work: Path, commit: str) -> None:
        _run_git(["init", "-q", "."], work, {})
        # The ``--`` keeps a commit that is not a ref from being read as a
        # fetch option (defense in depth on top of the hex validation).
        _run_git(
            ["fetch", "-q", "--depth", "1", "--no-tags", url, "--", commit],
            work,
            env,
        )
        _run_git(["checkout", "-q", "--detach", "FETCH_HEAD"], work, {})
        head = _run_git(["rev-parse", "HEAD"], work, {}).decode().strip()
        if head != commit:
            raise FetchError(f"fetched {head}, not the pinned commit")

    def _install(self, uri: str, commit: str, work: Path, scope: str) -> None:
        shutil.rmtree(work / ".git", ignore_errors=True)
        try:
            os.rename(work, self.tree_dir(uri, commit, scope))
        except OSError:
            # Another process installed the same commit first: keep theirs.
            if not self.has_tree(uri, commit, scope):
                raise
