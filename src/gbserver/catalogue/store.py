#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The on-disk store of fetched catalogue commits, and the git fetch into it.

Layout, for a catalogue uri and a pinned commit::

    <store>/<sha256 of uri>/<commit>/                 the tree (no .git)
    <store>/<sha256 of uri>/<commit>.meta/<version>.json   the release record
    <store>/<sha256 of uri>/<commit>.meta/<version>.sig    its signature
    <store>/<sha256 of uri>/<commit>.meta/<version>.result.json  verification

Nothing is fetched twice: a later resolution of the same (uri, commit) reads
the store without touching the network.
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

from gbserver.utils.git_auth import (
    GitTransport,
    get_git_transport,
    get_token_candidates,
    git_auth_env,
)
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: ``git+file`` catalogues count as this host for the allowlist.
LOCAL_HOST = "localhost"

_GIT_TIMEOUT_SECONDS = 300


class FetchError(RuntimeError):
    """A pinned commit or its release record could not be fetched."""


def catalogue_host(uri: str) -> str:
    """The host a git catalogue uri names, lowercased; ``git+file`` is localhost."""
    parsed = urlparse(uri)
    if parsed.scheme == "git+file":
        return LOCAL_HOST
    return (parsed.hostname or "").lower()


def uri_digest(uri: str) -> str:
    """The sha256 of a catalogue uri, hex."""
    return hashlib.sha256(uri.encode("utf-8")).hexdigest()


def _run_git(args: List[str], cwd: Path, env: Mapping[str, str]) -> bytes:
    full_env = {
        **os.environ,
        # Never prompt, never read a user's config, only the transports we use.
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "file:https:ssh",
        "GIT_CONFIG_NOSYSTEM": "1",
        **env,
    }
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
        raise FetchError(
            f"git {args[0]} failed: {message[-1] if message else done.returncode}"
        )
    return done.stdout


def _fetch_urls(uri: str, secrets: Optional[Mapping[str, str]]) -> List[Tuple]:
    """``(label, url, env)`` attempts, in order, to fetch from ``uri``.

    The credentials are the server's service tokens and the space's own
    secrets; ``secrets`` must not hold a user's.
    """
    parsed = urlparse(uri)
    path = parsed.path
    if parsed.scheme == "git+file":
        return [("file", "file://" + path, {})]
    host = parsed.hostname or ""
    netloc = host + (f":{parsed.port}" if parsed.port else "")
    https_url = f"https://{netloc}{path}"
    attempts: List[Tuple] = []

    def https_attempts() -> None:
        for token in [*get_token_candidates(host, secrets), None]:
            attempts.append(
                (
                    token.label if token else "anonymous",
                    https_url,
                    git_auth_env(host, token.token if token else None),
                )
            )

    if parsed.scheme == "git+https":
        https_attempts()
    elif parsed.scheme == "git+ssh":
        transport = get_git_transport()
        user = parsed.username or "git"
        if transport != GitTransport.HTTPS:
            port = f":{parsed.port}" if parsed.port else ""
            attempts.append(("ssh", f"ssh://{user}@{host}{port}{path}", {}))
        if transport != GitTransport.SSH:
            https_attempts()
    else:
        raise FetchError(f"unsupported catalogue uri scheme {parsed.scheme!r}")
    return attempts


class CatalogueStore:
    """Fetched catalogue commits, kept by (uri, commit)."""

    def __init__(self, root: Path) -> None:
        """Create the store at ``root`` (made on first use)."""
        self.root = Path(root)

    def _base(self, uri: str) -> Path:
        return self.root / uri_digest(uri)

    def tree_dir(self, uri: str, commit: str) -> Path:
        """The directory holding the tree of ``commit``."""
        return self._base(uri) / commit

    def meta_dir(self, uri: str, commit: str) -> Path:
        """The directory holding records and verification results of ``commit``."""
        return self._base(uri) / f"{commit}.meta"

    def has_tree(self, uri: str, commit: str) -> bool:
        """Whether the tree of ``commit`` is in the store."""
        return self.tree_dir(uri, commit).is_dir()

    def read_record(
        self, uri: str, commit: str, version: str
    ) -> Optional[Tuple[bytes, str]]:
        """The stored ``(record json, signature)`` of ``version``, or None."""
        meta = self.meta_dir(uri, commit)
        try:
            return (
                (meta / f"{version}.json").read_bytes(),
                (meta / f"{version}.sig").read_text(encoding="utf-8"),
            )
        except OSError:
            return None

    def read_result(self, uri: str, commit: str, version: str) -> Optional[Dict]:
        """The stored verification result of ``version``, or None."""
        try:
            data = json.loads(
                (self.meta_dir(uri, commit) / f"{version}.result.json").read_text(
                    encoding="utf-8"
                )
            )
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def write_result(self, uri: str, commit: str, version: str, result: Dict) -> None:
        """Keep a verification result next to the tree (atomically)."""
        meta = self.meta_dir(uri, commit)
        meta.mkdir(parents=True, exist_ok=True)
        self._atomic_write(
            meta / f"{version}.result.json", json.dumps(result).encode()
        )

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
        version: str,
        secrets: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Fetch what is missing of (uri, commit) and its ``version`` record.

        The tree is a shallow fetch of exactly ``commit``.  The record and its
        signature are committed after the release commit, so they are read from
        the tip of the repo's default branch; they are authenticated by the
        signature and by naming the pinned commit, not by where they were found.

        Args:
            uri: The catalogue uri (``git+https``, ``git+ssh`` or ``git+file``).
            commit: The pinned commit.
            version: The pinned version.
            secrets: The space's own secrets, for git credentials.

        Raises:
            FetchError: If the commit or the record cannot be fetched.
        """
        need_tree = not self.has_tree(uri, commit)
        need_record = self.read_record(uri, commit, version) is None
        if not (need_tree or need_record):
            return
        base = self._base(uri)
        base.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(dir=base, prefix=".fetch-"))
        try:
            errors = []
            for label, url, env in _fetch_urls(uri, secrets):
                try:
                    self._fetch_from(
                        url, env, work, commit, version, need_tree, need_record
                    )
                except FetchError as exc:
                    errors.append(f"{label}: {exc}")
                    shutil.rmtree(work, ignore_errors=True)
                    work.mkdir()
                    continue
                self._install(uri, commit, version, work, need_tree)
                return
            raise FetchError("; ".join(errors) or "no way to fetch")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    @staticmethod
    def _fetch_from(
        url: str,
        env: Mapping[str, str],
        work: Path,
        commit: str,
        version: str,
        need_tree: bool,
        need_record: bool,
    ) -> None:
        _run_git(["init", "-q", "."], work, {})
        if need_record:
            _run_git(
                ["fetch", "-q", "--depth", "1", "--no-tags", url, "HEAD"], work, env
            )
            for ext in ("json", "sig"):
                blob = _run_git(
                    ["show", f"FETCH_HEAD:releases/{version}.{ext}"], work, {}
                )
                (work / f".record.{ext}").write_bytes(blob)
        if need_tree:
            _run_git(
                ["fetch", "-q", "--depth", "1", "--no-tags", url, commit], work, env
            )
            _run_git(["checkout", "-q", "--detach", "FETCH_HEAD"], work, {})
            head = _run_git(["rev-parse", "HEAD"], work, {}).decode().strip()
            if head != commit:
                raise FetchError(f"fetched {head}, not the pinned commit")

    def _install(
        self, uri: str, commit: str, version: str, work: Path, need_tree: bool
    ) -> None:
        meta = self.meta_dir(uri, commit)
        if (work / ".record.json").is_file():
            meta.mkdir(parents=True, exist_ok=True)
            for ext in ("json", "sig"):
                self._atomic_write(
                    meta / f"{version}.{ext}", (work / f".record.{ext}").read_bytes()
                )
        if need_tree:
            shutil.rmtree(work / ".git", ignore_errors=True)
            (work / ".record.json").unlink(missing_ok=True)
            (work / ".record.sig").unlink(missing_ok=True)
            try:
                os.rename(work, self.tree_dir(uri, commit))
            except OSError:
                # Another process installed the same commit first: keep theirs.
                if not self.has_tree(uri, commit):
                    raise
