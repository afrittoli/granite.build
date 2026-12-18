#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Deterministic content hashes for the trees that make up a step.

A step's content hash covers the files in its own directory, any shared
files it declares (paths relative to the catalogue root), and the digests
of the container images it runs.  The hash is a release identity: two
releases with the same hash ran the same code, so the byte stream fed to
the hash must depend only on the tree's content, never on where the
catalogue lives, the order files were created in, or their timestamps.

The byte stream is framed so that distinct trees cannot produce the same
input: every path and content blob is length-prefixed, entries are sorted
by their POSIX path relative to the catalogue root, and files and symlinks
carry different type bytes.
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Protocol

HASH_PREFIX = "sha256:"


class ContentHashError(ValueError):
    """Raised when a step's content hash cannot be computed."""


DEFAULT_EXCLUDES: tuple[str, ...] = (
    "__pycache__",
    "*.pyc",
    ".pytest_cache",
    ".DS_Store",
)

_HASH_HEADER = b"gb-step-content-v1\n"
_DIR_HEADER = b"dir\n"
_SHARED_HEADER = b"shared\n"
_IMAGES_HEADER = b"images\n"

_IMAGE_REFERENCE_RE = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_READ_CHUNK_BYTES = 1024 * 1024


class _Hash(Protocol):  # pylint: disable=too-few-public-methods
    """The slice of a hash object's interface used here."""

    def update(self, data: bytes, /) -> None:
        """Add ``data`` to the running hash."""


@dataclass(frozen=True)
class _Entry:
    """One file or symlink to be written into the hash input.

    Attributes:
        relative_path: POSIX path relative to the catalogue root.
        kind: ``"f"`` for a regular file, ``"l"`` for a symlink.
        source: Filesystem path the entry is read from.
        size: Byte length of a regular file, from ``stat``.
        executable: Whether any execute bit is set on a regular file.
        target: The symlink's target string, encoded for the hash input.
    """

    relative_path: str
    kind: str
    source: Path
    size: int = 0
    executable: bool = False
    target: bytes = b""


def step_content_hash(
    catalogue_root: Path,
    step_dir: str,
    shared_files: Sequence[str] = (),
    image_digests: Sequence[str] = (),
    excludes: Sequence[str] = DEFAULT_EXCLUDES,
) -> str:
    """Return the content hash of a step tree.

    The hash covers ``step_dir`` recursively, the declared ``shared_files``
    (files or directories, also relative to ``catalogue_root``), and the
    sorted, de-duplicated ``image_digests``.  Paths are interpreted as POSIX
    paths relative to ``catalogue_root``.

    Args:
        catalogue_root: Root directory of the step catalogue.
        step_dir: Step directory, relative to ``catalogue_root``.
        shared_files: Additional files or directories, relative to
            ``catalogue_root``.  A path inside ``step_dir`` is already
            covered by the directory walk and is not hashed twice.
        image_digests: Container image references of the form
            ``registry/repo@sha256:<64 hex>``.
        excludes: fnmatch patterns matched against each path component;
            a matching file or directory (and everything below a matching
            directory) is skipped.

    Returns:
        ``"sha256:<64 hex>"``.

    Raises:
        ContentHashError: If a path is absolute, contains ``..``, escapes
            the catalogue root, or does not exist; if a symlink in the tree
            points outside the catalogue root; or if an image reference is
            malformed.
    """
    root = _resolved_root(catalogue_root)
    step_relative = _normalise_relative(step_dir, "step_dir")
    step_path, step_resolved = _resolve_inside(root, step_relative, step_dir)
    if not step_resolved.is_dir():
        raise ContentHashError(f"step_dir is missing or not a directory: {step_dir!r}")

    digest = hashlib.sha256()
    digest.update(_HASH_HEADER)

    digest.update(_DIR_HEADER)
    for entry in _directory_entries(root, step_relative, step_path, excludes):
        _write_entry(digest, entry)

    digest.update(_SHARED_HEADER)
    for entry in _shared_entries(root, step_relative, shared_files, excludes):
        _write_entry(digest, entry)

    digest.update(_IMAGES_HEADER)
    for reference in _normalise_images(image_digests):
        _write_bytes(digest, reference.encode("utf-8"))

    return HASH_PREFIX + digest.hexdigest()


def _resolved_root(catalogue_root: Path) -> Path:
    """Return the absolute catalogue root used for containment checks."""
    try:
        return catalogue_root.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ContentHashError(
            f"cannot resolve catalogue root {str(catalogue_root)!r}: {exc}"
        ) from exc


def _normalise_relative(raw: str, description: str) -> PurePosixPath:
    """Validate a catalogue-relative path and return it as a POSIX path.

    Absolute paths (in either POSIX or Windows syntax) and paths containing
    a ``..`` component are rejected.

    Args:
        raw: The caller-supplied path.
        description: Human-readable name of the argument, for messages.

    Returns:
        The normalised relative path.

    Raises:
        ContentHashError: If the path is absolute or contains ``..``.
    """
    posix = PurePosixPath(raw)
    windows = PureWindowsPath(raw)
    if posix.is_absolute() or windows.is_absolute() or windows.drive or windows.root:
        raise ContentHashError(
            f"{description} must be relative to the catalogue root: {raw!r}"
        )
    if ".." in posix.parts or ".." in windows.parts:
        raise ContentHashError(f"{description} must not contain '..': {raw!r}")
    return posix


def _resolve_inside(root: Path, relative: PurePosixPath, raw: str) -> tuple[Path, Path]:
    """Resolve a relative path and ensure it stays inside the catalogue root.

    Args:
        root: Resolved catalogue root.
        relative: Normalised catalogue-relative path.
        raw: The caller-supplied path, for messages.

    Returns:
        The unresolved candidate path and its resolved form.

    Raises:
        ContentHashError: If the path resolves outside the catalogue root.
    """
    candidate = root.joinpath(*relative.parts)
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ContentHashError(f"cannot resolve path {raw!r}: {exc}") from exc
    if not _is_within(resolved, root):
        raise ContentHashError(f"path resolves outside the catalogue root: {raw!r}")
    return candidate, resolved


def _is_within(path: Path, root: Path) -> bool:
    """Return whether ``path`` is ``root`` or lies below it."""
    return path == root or path.is_relative_to(root)


def _matches_excludes(name: str, excludes: Sequence[str]) -> bool:
    """Return whether a single path component matches an exclude pattern."""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in excludes)


def _path_is_excluded(relative: PurePosixPath, excludes: Sequence[str]) -> bool:
    """Return whether any component of ``relative`` is excluded."""
    return any(_matches_excludes(part, excludes) for part in relative.parts)


def _directory_entries(
    root: Path,
    step_relative: PurePosixPath,
    step_path: Path,
    excludes: Sequence[str],
) -> list[_Entry]:
    """Collect the entries of the step directory, sorted by relative path."""
    entries: dict[str, _Entry] = {}
    if not _path_is_excluded(step_relative, excludes):
        _walk_directory(root, step_path, step_relative, excludes, entries)
    return _sorted_entries(entries)


def _shared_entries(
    root: Path,
    step_relative: PurePosixPath,
    shared_files: Sequence[str],
    excludes: Sequence[str],
) -> list[_Entry]:
    """Collect the entries declared as shared, sorted by relative path.

    Shared paths that are already inside ``step_dir`` are skipped: they are
    part of the directory section.  Overlapping shared paths are de-duplicated
    by relative path.

    Args:
        root: Resolved catalogue root.
        step_relative: Normalised step directory path.
        shared_files: Declared shared paths.
        excludes: Exclude patterns.

    Returns:
        The shared entries, sorted by relative path.

    Raises:
        ContentHashError: If a shared path is invalid or does not exist.
    """
    entries: dict[str, _Entry] = {}
    for raw in shared_files:
        relative = _normalise_relative(raw, "shared path")
        if _path_is_excluded(relative, excludes):
            continue
        candidate, _ = _resolve_inside(root, relative, raw)
        if not os.path.lexists(candidate):
            raise ContentHashError(f"shared path does not exist: {raw!r}")
        if relative == step_relative or step_relative in relative.parents:
            # Already covered by the directory section, but its existence is
            # still part of the shared-path contract.
            continue
        _collect_shared_path(root, candidate, relative, excludes, entries)
    return _sorted_entries(entries)


def _collect_shared_path(
    root: Path,
    candidate: Path,
    relative: PurePosixPath,
    excludes: Sequence[str],
    entries: dict[str, _Entry],
) -> None:
    """Add the file, symlink, or directory tree at ``candidate`` to ``entries``."""
    try:
        info = os.lstat(candidate)
    except OSError as exc:
        raise ContentHashError(
            f"cannot stat shared path {relative.as_posix()!r}: {exc}"
        ) from exc

    relative_path = relative.as_posix()
    if stat.S_ISLNK(info.st_mode):
        entries[relative_path] = _Entry(
            relative_path=relative_path,
            kind="l",
            source=candidate,
            target=_symlink_target(root, candidate, relative_path),
        )
    elif stat.S_ISDIR(info.st_mode):
        _walk_directory(root, candidate, relative, excludes, entries)
    elif stat.S_ISREG(info.st_mode):
        entries[relative_path] = _file_entry(candidate, relative_path, info)
    else:
        raise ContentHashError(f"non-regular file in shared path: {relative_path!r}")


def _walk_directory(
    root: Path,
    directory: Path,
    relative: PurePosixPath,
    excludes: Sequence[str],
    entries: dict[str, _Entry],
) -> None:
    """Recursively collect files and symlinks below ``directory``.

    Directories themselves contribute no entry, so empty directories do not
    affect the hash.  Symlinks are recorded as links and never followed.

    Args:
        root: Resolved catalogue root.
        directory: Directory to scan.
        relative: Its POSIX path relative to the catalogue root.
        excludes: Exclude patterns.
        entries: Accumulator keyed by relative path.

    Raises:
        ContentHashError: If a directory cannot be read, a non-regular file
            (FIFO, socket, device) is encountered, or a symlink escapes the
            catalogue root.
    """
    try:
        with os.scandir(directory) as iterator:
            children = list(iterator)
    except OSError as exc:
        raise ContentHashError(
            f"cannot read directory {relative.as_posix()!r}: {exc}"
        ) from exc

    for child in children:
        name = child.name
        if _matches_excludes(name, excludes):
            continue
        child_relative = relative / name
        child_relative_path = child_relative.as_posix()
        child_path = Path(child.path)
        try:
            if child.is_symlink():
                entries[child_relative_path] = _Entry(
                    relative_path=child_relative_path,
                    kind="l",
                    source=child_path,
                    target=_symlink_target(root, child_path, child_relative_path),
                )
            elif child.is_dir(follow_symlinks=False):
                _walk_directory(root, child_path, child_relative, excludes, entries)
            elif child.is_file(follow_symlinks=False):
                info = child.stat(follow_symlinks=False)
                entries[child_relative_path] = _file_entry(
                    child_path, child_relative_path, info
                )
            else:
                raise ContentHashError(
                    f"non-regular file in step tree: {child_relative_path!r}"
                )
        except OSError as exc:
            raise ContentHashError(
                f"cannot inspect path {child_relative_path!r}: {exc}"
            ) from exc


def _file_entry(path: Path, relative_path: str, info: os.stat_result) -> _Entry:
    """Build a regular-file entry from its ``stat`` result."""
    return _Entry(
        relative_path=relative_path,
        kind="f",
        source=path,
        size=info.st_size,
        executable=bool(info.st_mode & 0o111),
    )


def _symlink_target(root: Path, path: Path, relative_path: str) -> bytes:
    """Return a symlink's target string, rejecting escapes from the root.

    The link is not followed when hashing; this check only enforces that the
    tree does not depend on anything outside the catalogue.

    Args:
        root: Resolved catalogue root.
        path: The symlink.
        relative_path: Its POSIX path relative to the catalogue root.

    Returns:
        The target string encoded as bytes.

    Raises:
        ContentHashError: If the link cannot be read or its target resolves
            outside the catalogue root.
    """
    try:
        target = os.readlink(path)
    except OSError as exc:
        raise ContentHashError(f"cannot read symlink {relative_path!r}: {exc}") from exc
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ContentHashError(
            f"cannot resolve symlink {relative_path!r}: {exc}"
        ) from exc
    if not _is_within(resolved, root):
        raise ContentHashError(
            f"symlink {relative_path!r} points outside the catalogue root: "
            f"{target!r}"
        )
    return target.encode("utf-8", "surrogateescape")


def _sorted_entries(entries: dict[str, _Entry]) -> list[_Entry]:
    """Return entries sorted by their catalogue-relative POSIX path."""
    return [entries[key] for key in sorted(entries)]


def _normalise_images(image_digests: Sequence[str]) -> list[str]:
    """Validate, sort, and de-duplicate image digest references.

    Args:
        image_digests: References of the form
            ``registry/repo@sha256:<64 hex>``.

    Returns:
        The distinct references in sorted order.

    Raises:
        ContentHashError: If a reference is malformed.
    """
    unique: set[str] = set()
    for reference in image_digests:
        if not isinstance(reference, str) or not _IMAGE_REFERENCE_RE.fullmatch(
            reference
        ):
            raise ContentHashError(f"invalid image digest reference: {reference!r}")
        unique.add(reference)
    return sorted(unique)


def _write_entry(digest: _Hash, entry: _Entry) -> None:
    """Frame one file or symlink entry into the hash input."""
    digest.update(entry.kind.encode("ascii"))
    path_bytes = entry.relative_path.encode("utf-8", "surrogateescape")
    _write_bytes(digest, path_bytes)
    if entry.kind == "f":
        digest.update(b"x" if entry.executable else b"-")
        digest.update(entry.size.to_bytes(8, "big"))
        _stream_file(digest, entry)
    else:
        _write_bytes(digest, entry.target)


def _write_bytes(digest: _Hash, data: bytes) -> None:
    """Write an 8-byte big-endian length followed by ``data``."""
    digest.update(len(data).to_bytes(8, "big"))
    digest.update(data)


def _stream_file(digest: _Hash, entry: _Entry) -> None:
    """Stream a regular file's bytes into the hash input.

    The length is taken from ``stat`` before reading, and the file is read in
    chunks so large files are never loaded whole into memory.  After the
    recorded length, one more byte is read: if it yields data, the file grew
    while being hashed and the hash would not describe a single tree state.

    Args:
        digest: The hash being accumulated.
        entry: The file entry, carrying its ``stat`` size.

    Raises:
        ContentHashError: If the file cannot be read or changes size while
            being hashed.
    """
    remaining = entry.size
    try:
        with open(entry.source, "rb") as stream:
            while remaining > 0:
                chunk = stream.read(min(_READ_CHUNK_BYTES, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
            if remaining:
                raise ContentHashError(
                    f"file changed size while being hashed: {entry.relative_path!r}"
                )
            if stream.read(1):
                raise ContentHashError(
                    f"file changed size while being hashed: {entry.relative_path!r}"
                )
    except OSError as exc:
        raise ContentHashError(
            f"cannot read file {entry.relative_path!r}: {exc}"
        ) from exc
