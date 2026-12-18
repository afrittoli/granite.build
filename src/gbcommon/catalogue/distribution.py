#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Python-package and OCI-artifact channels for catalogue releases.

A release is a catalogue tree plus the canonical JSON of its signed release
record and the base64 signature over those bytes.  Servers that cannot reach
git obtain the same three things from a Python package index or an OCI
registry and then verify them with :func:`gbcommon.catalogue.signing.verify_release`
and :func:`gbcommon.catalogue.release.verify_tree`.

Both channels are transport only.  Building an archive never executes code,
and unpacking one only extracts regular files: absolute paths, ``..``
components, symbolic links, hard links and device nodes are rejected before
anything is written.  No function has a default index or registry, and plain
HTTP is only accepted for ``localhost`` and ``127.0.0.1``.

Proxies and CA bundles come from the environment (``HTTP_PROXY``,
``HTTPS_PROXY``, ``NO_PROXY``, ``REQUESTS_CA_BUNDLE`` and ``SSL_CERT_FILE``);
``~/.netrc`` credentials are never used.
"""

from __future__ import annotations

import base64
import csv
import fnmatch
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import tarfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)

import requests

from gbcommon.catalogue.contenthash import DEFAULT_EXCLUDES
from gbcommon.catalogue.release import ReleaseRecord

HTTP_TIMEOUT = 30
_MAX_REDIRECTS = 3

MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
ARTIFACT_TYPE = "application/vnd.granite-build.catalogue.v1"
CONFIG_MEDIA_TYPE = "application/vnd.granite-build.catalogue.config.v1+json"
TREE_MEDIA_TYPE = "application/vnd.granite-build.catalogue.tree.v1.tar+gzip"
RECORD_MEDIA_TYPE = "application/vnd.granite-build.catalogue.release.v1+json"
SIGNATURE_MEDIA_TYPE = "application/vnd.granite-build.catalogue.signature.v1"

_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1"})
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
_REPOSITORY_SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_WHEEL_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_ROOT_EXCLUDED_NAMES = frozenset({".git", "releases"})


class DistributionError(ValueError):
    """Raised when a release cannot be packaged, published, fetched or unpacked."""


@dataclass(frozen=True)
class ReleaseBundle:
    """The three parts of a release, as transported by either channel.

    Attributes:
        tree: Directory holding the catalogue tree.
        record_json: The exact bytes that were signed.
        signature: The base64 encoded signature over ``record_json``.
    """

    tree: Path
    record_json: bytes
    signature: str


@dataclass(frozen=True)
class _TreeFile:
    """A regular file in a catalogue tree."""

    relative_path: str
    source: Path
    mode: int
    size: int


# ---------------------------------------------------------------------------
# URLs and HTTP


def _validate_url(url: str) -> str:
    """Return ``url`` if it is HTTPS or plain HTTP on the local host.

    Args:
        url: The URL to check.

    Returns:
        The URL unchanged.

    Raises:
        DistributionError: If the URL has no host, uses a scheme other than
            HTTP(S), or uses plain HTTP for a non-local host.
    """
    if not isinstance(url, str) or not url:
        raise DistributionError("a target URL is required")
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError as exc:
        raise DistributionError(f"invalid URL {url!r}: {exc}") from exc
    if parts.scheme == "https" and host:
        return url
    if parts.scheme == "http" and host in _LOCAL_HTTP_HOSTS:
        return url
    raise DistributionError(
        f"refusing URL {url!r}: plain HTTP is only allowed for localhost "
        "and 127.0.0.1"
    )


def _no_netrc_auth(request: Any) -> Any:
    """Return ``request`` unchanged, keeping ``requests`` out of ``~/.netrc``.

    ``Session.prepare_request`` only skips its netrc lookup when the request
    auth is truthy, so an explicit ``auth=None`` is not enough.
    """
    return request


def _ignore_redirects(*args: Any, **kwargs: Any) -> Any:
    """Return an empty redirect iterator.

    ``Session.send`` resolves a redirect even when ``allow_redirects`` is
    false, to populate ``Response.next``.  That would consult ``~/.netrc`` and
    could fail on a malformed ``Location`` before :func:`_request` gets to
    validate it, so redirects are resolved only in :func:`_request`.
    """
    return iter(())


def _request(
    method: str,
    url: str,
    *,
    allowed: Sequence[int] = (200,),
    follow_redirects: bool = False,
    **kwargs: Any,
) -> requests.Response:
    """Make one HTTP request with a timeout, rejecting redirects by default.

    Proxies and CA bundles come from the environment.  Every request carries
    an explicit ``auth`` so ``~/.netrc`` is never consulted.

    Args:
        method: HTTP method.
        url: Target URL; validated by :func:`_validate_url`.
        allowed: HTTP status codes that are not errors for this call.
        follow_redirects: Follow up to :data:`_MAX_REDIRECTS` redirects, after
            validating each ``Location`` with :func:`_validate_url`.
        kwargs: Passed to :meth:`requests.Session.request`.

    Returns:
        The final response.

    Raises:
        DistributionError: On a URL policy violation, a transport error, a
            refused or invalid redirect, too many redirects, or a status code
            outside ``allowed``.
    """
    _validate_url(url)
    kwargs.setdefault("timeout", HTTP_TIMEOUT)
    kwargs.setdefault("allow_redirects", False)
    if not kwargs.get("auth"):
        kwargs["auth"] = _no_netrc_auth
    try:
        with requests.Session() as session:
            # Keep proxy and CA bundle configuration from the environment.
            # Redirects are resolved manually below, so disable requests'
            # resolver: it would consult ~/.netrc and could choke on a
            # malformed Location before we validate it.
            session.trust_env = True
            session.resolve_redirects = _ignore_redirects  # type: ignore[method-assign]
            for redirect in range(_MAX_REDIRECTS + 1):
                response = session.request(method, url, **kwargs)
                if not 300 <= response.status_code < 400:
                    break
                location = response.headers.get("Location", "")
                if not follow_redirects:
                    raise DistributionError(
                        f"{method} {url}: unexpected redirect to {location!r}"
                    )
                if not location:
                    raise DistributionError(
                        f"{method} {url}: redirect without a Location header"
                    )
                if redirect == _MAX_REDIRECTS:
                    raise DistributionError(
                        f"{method} {url}: more than {_MAX_REDIRECTS} redirects"
                    )
                try:
                    url = urljoin(url, location)
                except ValueError as exc:
                    raise DistributionError(
                        f"{method} {url}: invalid redirect location "
                        f"{location!r}: {exc}"
                    ) from exc
                _validate_url(url)
    except requests.RequestException as exc:
        raise DistributionError(f"{method} {url} failed: {exc}") from exc
    if response.status_code not in allowed:
        detail = response.text[:500] if response.content else ""
        raise DistributionError(
            f"{method} {url}: HTTP {response.status_code}: {detail}"
        )
    return response


def _registry_base(registry: str) -> str:
    """Validate a registry base URL and strip an optional ``/v2`` suffix."""
    if not isinstance(registry, str) or not registry.strip():
        raise DistributionError("a registry URL is required")
    url = _validate_url(registry.strip()).rstrip("/")
    parts = urlsplit(url)
    if parts.query or parts.fragment:
        raise DistributionError(f"registry URL must not have a query: {registry!r}")
    if parts.path.endswith("/v2"):
        url = url[: -len("/v2")]
    return url.rstrip("/")


def _repository_path(repository: str) -> str:
    """Validate and URL-quote an OCI repository path."""
    if not isinstance(repository, str) or not repository:
        raise DistributionError("an OCI repository is required")
    if repository.startswith("/") or repository.endswith("/"):
        raise DistributionError(f"invalid OCI repository {repository!r}")
    segments = repository.split("/")
    if any(not _REPOSITORY_SEGMENT_RE.fullmatch(segment) for segment in segments):
        raise DistributionError(f"invalid OCI repository {repository!r}")
    return "/".join(quote(segment, safe="._-") for segment in segments)


def _reference_path(reference: str) -> str:
    """Validate an OCI tag or digest reference for use in a URL path."""
    if not isinstance(reference, str) or not reference:
        raise DistributionError("an OCI tag or digest reference is required")
    if _DIGEST_RE.fullmatch(reference) or _TAG_RE.fullmatch(reference):
        return reference
    raise DistributionError(f"invalid OCI reference {reference!r}")


def _tag_path(tag: str) -> str:
    """Validate an OCI tag for use in a URL path."""
    if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
        raise DistributionError(f"invalid OCI tag {tag!r}")
    return tag


def _same_service(base: str, url: str) -> bool:
    """Return whether ``url`` names the same service as ``base``.

    Local registries are often reached interchangeably as ``localhost`` and
    ``127.0.0.1``; those are treated as the same host.  Anything else must
    match scheme, host and port exactly, so an upload location cannot send
    release content to a third party.
    """
    left = urlsplit(base)
    right = urlsplit(url)
    if left.scheme != right.scheme:
        return False
    try:
        left_port = left.port or _default_port(left.scheme)
        right_port = right.port or _default_port(right.scheme)
    except ValueError:
        return False
    if left_port != right_port:
        return False
    left_host = (left.hostname or "").lower()
    right_host = (right.hostname or "").lower()
    if left_host == right_host:
        return True
    return left_host in _LOCAL_HTTP_HOSTS and right_host in _LOCAL_HTTP_HOSTS


def _default_port(scheme: str) -> int | None:
    """Return the default port for an HTTP(S) scheme."""
    return {"http": 80, "https": 443}.get(scheme)


def _upload_url(base: str, location: str, digest: str) -> str:
    """Build the PUT URL for a monolithic blob upload."""
    url = urljoin(f"{base}/", location)
    _validate_url(url)
    if not _same_service(base, url):
        raise DistributionError(
            f"registry upload location {url!r} does not belong to {base!r}"
        )
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["digest"] = digest
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


# ---------------------------------------------------------------------------
# Catalogue tree


def _is_default_excluded(name: str) -> bool:
    """Return whether a path component matches a default exclude pattern."""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in DEFAULT_EXCLUDES)


def _tree_entries(root: Path) -> tuple[list[str], list[_TreeFile]]:
    """Collect the directories and regular files of a catalogue tree.

    ``.git`` is skipped at any depth.  ``releases`` is skipped at the
    catalogue root, which is where ``gb catalogue release`` writes records.
    :data:`contenthash.DEFAULT_EXCLUDES` patterns apply at any depth.  Links
    and special files are rejected: an archive that contains them could not
    be unpacked by this module.

    Args:
        root: The catalogue root directory.

    Returns:
        Sorted directory paths and sorted regular-file entries.

    Raises:
        DistributionError: If the root is not a directory or the tree holds a
            symbolic link, a special file, or an unreadable entry.
    """
    root = Path(root)
    if not root.is_dir():
        raise DistributionError(f"catalogue root is not a directory: {root}")
    directories: set[str] = set()
    files: list[_TreeFile] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            if name == ".git" or _is_default_excluded(name):
                continue
            if current == root and name in _ROOT_EXCLUDED_NAMES:
                continue
            path = current / name
            relative = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
            except OSError as exc:
                raise DistributionError(f"cannot stat {relative!r}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                raise DistributionError(
                    f"catalogue tree contains a symbolic link: {relative!r}"
                )
            if not stat.S_ISDIR(info.st_mode):
                raise DistributionError(
                    f"catalogue tree contains a non-regular file: {relative!r}"
                )
            directories.add(relative)
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            if name == ".git" or _is_default_excluded(name):
                continue
            if current == root and name in _ROOT_EXCLUDED_NAMES:
                continue
            path = current / name
            relative = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
            except OSError as exc:
                raise DistributionError(f"cannot stat {relative!r}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                raise DistributionError(
                    f"catalogue tree contains a symbolic link: {relative!r}"
                )
            if not stat.S_ISREG(info.st_mode):
                raise DistributionError(
                    f"catalogue tree contains a non-regular file: {relative!r}"
                )
            mode = 0o755 if info.st_mode & 0o111 else 0o644
            files.append(
                _TreeFile(
                    relative_path=relative,
                    source=path,
                    mode=mode,
                    size=info.st_size,
                )
            )
    files.sort(key=lambda item: item.relative_path)
    return sorted(directories), files


def _validate_member_name(name: str) -> PurePosixPath:
    """Validate an archive member name and return it as a relative path.

    Args:
        name: The member name from a zip or tar archive.

    Returns:
        The normalised relative path.

    Raises:
        DistributionError: If the name is absolute, has a ``..`` component,
            uses Windows path syntax, or is otherwise unsafe to extract.
    """
    if not isinstance(name, str) or not name or "\x00" in name:
        raise DistributionError(f"unsafe archive member {name!r}: invalid name")
    posix = PurePosixPath(name)
    windows = PureWindowsPath(name)
    if posix.is_absolute() or windows.is_absolute() or windows.drive or windows.root:
        raise DistributionError(
            f"unsafe archive member {name!r}: absolute paths are not allowed"
        )
    if ".." in posix.parts or ".." in windows.parts:
        raise DistributionError(
            f"unsafe archive member {name!r}: '..' components are not allowed"
        )
    if "\\" in name:
        raise DistributionError(
            f"unsafe archive member {name!r}: backslashes are not allowed"
        )
    parts = tuple(part for part in posix.parts if part not in ("", "."))
    if not parts:
        raise DistributionError(f"unsafe archive member {name!r}: empty path")
    return PurePosixPath(*parts)


def _safe_target(destination: Path, relative: PurePosixPath, member: str) -> Path:
    """Return the extraction path for ``relative``, ensuring it stays in ``destination``."""
    destination_resolved = destination.resolve(strict=False)
    target = destination.joinpath(*relative.parts)
    try:
        resolved = target.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise DistributionError(
            f"unsafe archive member {member!r}: cannot resolve destination: {exc}"
        ) from exc
    if not resolved.is_relative_to(destination_resolved):
        raise DistributionError(
            f"unsafe archive member {member!r}: extracts outside the destination"
        )
    return target


# ---------------------------------------------------------------------------
# Python package (wheel)


def _parse_record(record_json: bytes) -> ReleaseRecord:
    """Parse a release record, normalising failure to DistributionError."""
    try:
        return ReleaseRecord.from_json(record_json)
    except ValueError as exc:
        raise DistributionError(f"invalid release record: {exc}") from exc


def _package_directory(record: ReleaseRecord) -> str:
    """Return the wheel's top-level package directory name."""
    return f"gb_catalogue_{record.catalogue.replace('-', '_')}"


def _distribution_name(record: ReleaseRecord) -> str:
    """Return the distribution name used in wheel metadata."""
    return f"gb-catalogue-{record.catalogue}"


def _wheel_filename(record: ReleaseRecord) -> str:
    """Return the wheel file name for a release."""
    distribution = _wheel_distribution_name(_distribution_name(record))
    return f"{distribution}-{record.version}-py3-none-any.whl"


def _metadata_bytes(record: ReleaseRecord) -> bytes:
    """Render the wheel's ``METADATA`` file."""
    return (
        "Metadata-Version: 2.1\n"
        f"Name: {_distribution_name(record)}\n"
        f"Version: {record.version}\n"
        f"Summary: Granite.build catalogue release "
        f"{record.catalogue} {record.version}\n"
        "\n"
    ).encode("utf-8")


def _wheel_info_bytes() -> bytes:
    """Render the wheel's ``WHEEL`` file."""
    return (
        "Wheel-Version: 1.0\n"
        "Generator: gb-catalogue\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
        "\n"
    ).encode("utf-8")


def _record_hash(data: bytes) -> str:
    """Return a PEP 376 ``sha256=`` URL-safe base64 digest without padding."""
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
    return f"sha256={digest.rstrip(b'=').decode('ascii')}"


def _record_bytes(entries: dict[str, tuple[bytes, int]], record_path: str) -> bytes:
    """Render a wheel ``RECORD`` file.

    Args:
        entries: Archive path to ``(content, mode)`` for every file except
            ``RECORD`` itself.
        record_path: Archive path of ``RECORD``.

    Returns:
        The CSV encoded record, sorted by archive path.
    """
    rows: list[tuple[str, str, str]] = []
    for path, (data, _mode) in entries.items():
        rows.append((path, _record_hash(data), str(len(data))))
    rows.append((record_path, "", ""))
    rows.sort(key=lambda row: row[0])
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", quotechar='"', lineterminator="\n")
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _signature_bytes(signature: str) -> bytes:
    """Encode a base64 signature as the bytes stored in an archive."""
    if not isinstance(signature, str):
        raise DistributionError("signature must be a base64 string")
    try:
        return signature.encode("ascii")
    except UnicodeEncodeError as exc:
        raise DistributionError("signature must be a base64 string") from exc


def build_wheel(
    root: Path,
    record_json: bytes,
    signature: str,
    out_dir: Path,
) -> Path:
    """Build a wheel that carries a catalogue tree and its release record.

    The wheel is an archive, not an installable Python package: nothing in it
    is imported or executed.  Its entries, timestamps and modes are fixed so
    two builds of the same tree and record are byte-identical.

    Args:
        root: The catalogue root directory.
        record_json: The exact canonical JSON bytes that were signed.
        signature: The base64 signature over ``record_json``.
        out_dir: Directory to write the wheel into.

    Returns:
        The path of the wheel.

    Raises:
        DistributionError: If the record is invalid or the tree cannot be read.
    """
    record = _parse_record(record_json)
    _, tree_files = _tree_entries(Path(root))
    package_dir = _package_directory(record)
    dist_info = f"{package_dir}-{record.version}.dist-info"

    entries: dict[str, tuple[bytes, int]] = {}
    for item in tree_files:
        try:
            data = item.source.read_bytes()
        except OSError as exc:
            raise DistributionError(
                f"cannot read catalogue file {item.relative_path!r}: {exc}"
            ) from exc
        entries[f"{package_dir}/tree/{item.relative_path}"] = (data, item.mode)
    entries[f"{package_dir}/release.json"] = (bytes(record_json), 0o644)
    entries[f"{package_dir}/release.sig"] = (_signature_bytes(signature), 0o644)
    entries[f"{dist_info}/METADATA"] = (_metadata_bytes(record), 0o644)
    entries[f"{dist_info}/WHEEL"] = (_wheel_info_bytes(), 0o644)
    record_path = f"{dist_info}/RECORD"
    entries[record_path] = (_record_bytes(entries, record_path), 0o644)

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = out_dir / _wheel_filename(record)
    try:
        with zipfile.ZipFile(
            wheel_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as archive:
            for name in sorted(entries):
                data, mode = entries[name]
                info = zipfile.ZipInfo(name, date_time=_WHEEL_TIMESTAMP)
                info.create_system = 3
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (stat.S_IFREG | mode) << 16
                archive.writestr(info, data)
    except (OSError, zipfile.BadZipFile) as exc:
        raise DistributionError(f"cannot write wheel {wheel_path}: {exc}") from exc
    return wheel_path


def unpack_wheel(wheel: Path, dest: Path) -> ReleaseBundle:
    """Extract a release wheel without importing or installing anything.

    Every member is validated before any file is written.  Absolute paths,
    ``..`` components, links and special files are rejected.

    Args:
        wheel: The wheel to unpack.
        dest: Directory to extract into.

    Returns:
        The extracted tree, signed record bytes and signature.

    Raises:
        DistributionError: If the wheel is malformed, a member is unsafe, or
            the wheel does not contain exactly one release.
    """
    wheel = Path(wheel)
    dest = Path(dest)
    try:
        archive = zipfile.ZipFile(wheel, mode="r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise DistributionError(f"cannot open wheel {wheel}: {exc}") from exc

    with archive:
        infos = archive.infolist()
        seen: set[str] = set()
        file_members: dict[str, str] = {}
        for info in infos:
            relative = _validate_member_name(info.filename)
            key = relative.as_posix()
            if key in seen:
                raise DistributionError(
                    f"unsafe archive member {info.filename!r}: duplicate path"
                )
            seen.add(key)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise DistributionError(
                    f"unsafe archive member {info.filename!r}: "
                    "symbolic links are not allowed"
                )
            is_dir = info.filename.endswith("/") or stat.S_ISDIR(mode)
            file_type = stat.S_IFMT(mode)
            if not is_dir and file_type not in (0, stat.S_IFREG):
                raise DistributionError(
                    f"unsafe archive member {info.filename!r}: "
                    "special files are not allowed"
                )
            if not is_dir:
                file_members[key] = info.filename

        # A file cannot be the parent of another member: extraction would fail
        # with a raw FileExistsError when creating the child's directory.
        for info in infos:
            relative = _validate_member_name(info.filename)
            for parent in relative.parents:
                parent_key = parent.as_posix()
                if parent_key == ".":
                    break
                if parent_key in file_members:
                    raise DistributionError(
                        f"unsafe archive member {info.filename!r}: parent "
                        f"{file_members[parent_key]!r} is also a file member"
                    )

        try:
            dest.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DistributionError(f"cannot create destination {dest}: {exc}") from exc
        for info in infos:
            relative = _validate_member_name(info.filename)
            mode = info.external_attr >> 16
            is_dir = info.filename.endswith("/") or stat.S_ISDIR(mode)
            target = _safe_target(dest, relative, info.filename)
            try:
                if is_dir:
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                data = archive.read(info)
                target.write_bytes(data)
                target.chmod(0o755 if mode & 0o111 else 0o644)
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                raise DistributionError(
                    f"cannot extract archive member {info.filename!r}: {exc}"
                ) from exc

    release_files = sorted(dest.glob("gb_catalogue_*/release.json"))
    if len(release_files) != 1:
        raise DistributionError(
            "wheel must contain exactly one gb_catalogue_*/release.json"
        )
    package_dir = release_files[0].parent
    tree = package_dir / "tree"
    signature_path = package_dir / "release.sig"
    if not tree.is_dir() or not signature_path.is_file():
        raise DistributionError(
            "wheel must contain a tree directory and release.sig next to "
            "release.json"
        )
    try:
        record_json = release_files[0].read_bytes()
        signature = signature_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise DistributionError(f"cannot read release from wheel: {exc}") from exc
    return ReleaseBundle(tree=tree, record_json=record_json, signature=signature)


def _wheel_metadata(wheel: Path) -> tuple[str, str]:
    """Read the ``Name`` and ``Version`` headers from a wheel's METADATA."""
    try:
        with zipfile.ZipFile(wheel, mode="r") as archive:
            names = [
                name
                for name in archive.namelist()
                if name.endswith(".dist-info/METADATA")
            ]
            if len(names) != 1:
                raise DistributionError(
                    "wheel must contain exactly one .dist-info/METADATA"
                )
            message = BytesParser().parsebytes(archive.read(names[0]))
    except DistributionError:
        raise
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise DistributionError(f"cannot read wheel metadata: {exc}") from exc
    name = message.get("Name")
    version = message.get("Version")
    if not name or not version:
        raise DistributionError("wheel METADATA must have Name and Version")
    return str(name), str(version)


def publish_wheel(
    wheel: Path,
    upload_url: str,
    username: str,
    password: str,
) -> None:
    """Upload a wheel through the legacy PyPI upload API.

    Args:
        wheel: The wheel to upload.
        upload_url: The index's upload endpoint.
        username: Basic-auth user name.
        password: Basic-auth password.

    Raises:
        DistributionError: If the URL is not allowed, the wheel is malformed,
            or the index rejects the upload.
    """
    wheel = Path(wheel)
    name, version = _wheel_metadata(wheel)
    try:
        content = wheel.read_bytes()
    except OSError as exc:
        raise DistributionError(f"cannot read wheel {wheel}: {exc}") from exc
    fields = {
        ":action": "file_upload",
        "protocol_version": "1",
        "name": name,
        "version": version,
        "filetype": "bdist_wheel",
        "pyversion": "py3",
        "metadata_version": "2.1",
        "sha256_digest": hashlib.sha256(content).hexdigest(),
    }
    _request(
        "POST",
        upload_url,
        allowed=(200, 201),
        data=fields,
        files={
            "content": (
                wheel.name,
                content,
                "application/octet-stream",
            )
        },
        auth=(username, password),
    )


class _LinkParser(HTMLParser):
    """Collect the hrefs of the anchors on a PEP 503 simple page."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for key, value in attrs:
            if key.lower() == "href" and value:
                self.hrefs.append(value)


def _normalise_package_name(package: str) -> str:
    """Return the PEP 503 normalised form of a distribution name."""
    return re.sub(r"[-_.]+", "-", package).lower()


def _wheel_distribution_name(package: str) -> str:
    """Return a wheel filename's distribution component for ``package``.

    The component is the PEP 503 normalised name with ``-`` replaced by ``_``
    (PEP 427 escaping).  Both building and fetching wheel names use this, so a
    name with runs of ``-``, ``_`` or ``.`` resolves to the same file.
    """
    return _normalise_package_name(package).replace("-", "_")


def fetch_wheel(
    simple_url: str,
    package: str,
    version: str,
    dest_dir: Path,
) -> Path:
    """Download a wheel for ``package`` and ``version`` from a simple index.

    Args:
        simple_url: Base URL of the PEP 503 simple index.
        package: The distribution name, e.g. ``gb-catalogue-acme-eval``.
        version: The exact version to fetch.
        dest_dir: Directory to write the downloaded wheel into.

    Returns:
        The path of the downloaded wheel.

    Raises:
        DistributionError: If the URL is not allowed, the index has no
            matching wheel, the download fails, or the ``#sha256=`` fragment
            does not match the content.
    """
    if not isinstance(package, str) or not package:
        raise DistributionError("a package name is required")
    if not isinstance(version, str) or not version:
        raise DistributionError("a package version is required")
    normalised = _normalise_package_name(package)
    page_url = f"{simple_url.rstrip('/')}/{quote(normalised)}"
    if not page_url.endswith("/"):
        page_url += "/"
    response = _request("GET", page_url)
    parser = _LinkParser()
    try:
        parser.feed(response.text)
    except Exception as exc:  # HTMLParser raises a variety of exceptions
        raise DistributionError(f"cannot parse simple page {page_url}: {exc}") from exc

    expected_filename = (
        f"{_wheel_distribution_name(package)}-{version}-py3-none-any.whl"
    )
    matches: list[str] = []
    for href in parser.hrefs:
        url = urljoin(page_url, href)
        filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        if filename == expected_filename:
            matches.append(url)
    if not matches:
        raise DistributionError(f"no wheel for {package} {version} at {page_url}")

    download_url = matches[0]
    parts = urlsplit(download_url)
    fragment = parts.fragment
    # Fragments are client-side only; do not send them on the request line.
    fetch_url = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    downloaded = _request("GET", fetch_url, follow_redirects=True)
    expected_hash = ""
    for part in fragment.split("&"):
        if part.startswith("sha256="):
            expected_hash = part[len("sha256=") :]
            break
    if expected_hash:
        actual_hash = hashlib.sha256(downloaded.content).hexdigest()
        if actual_hash != expected_hash.lower():
            raise DistributionError(
                f"sha256 mismatch for {download_url}: "
                f"expected {expected_hash}, got {actual_hash}"
            )

    filename = unquote(parts.path.rsplit("/", 1)[-1])
    if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename:
        raise DistributionError(f"unsafe wheel file name {filename!r}")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    destination = dest_dir / filename
    try:
        destination.write_bytes(downloaded.content)
    except OSError as exc:
        raise DistributionError(f"cannot write {destination}: {exc}") from exc
    return destination


# ---------------------------------------------------------------------------
# OCI artifact


def _canonical_json(value: Any) -> bytes:
    """Return compact, key-sorted JSON bytes."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(data: bytes) -> str:
    """Return ``sha256:<hex>`` for ``data``."""
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _descriptor(media_type: str, data: bytes) -> dict[str, Any]:
    """Build an OCI content descriptor for ``data``."""
    return {
        "mediaType": media_type,
        "digest": _digest(data),
        "size": len(data),
    }


def _tree_tar_gz(root: Path) -> bytes:
    """Return the deterministic tar+gzip layer for a catalogue tree."""
    directories, files = _tree_entries(Path(root))
    items: list[tuple[str, bool, _TreeFile | None]] = [
        (directory, True, None) for directory in directories
    ] + [(item.relative_path, False, item) for item in files]
    items.sort(key=lambda entry: entry[0])

    raw = io.BytesIO()
    with gzip.GzipFile(
        filename="",
        mode="wb",
        fileobj=raw,
        compresslevel=9,
        mtime=0,
    ) as compressed:
        with tarfile.open(
            fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT
        ) as archive:
            for relative, is_dir, item in items:
                info = tarfile.TarInfo(relative)
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                if is_dir:
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    info.size = 0
                    archive.addfile(info)
                    continue
                assert item is not None
                info.type = tarfile.REGTYPE
                info.mode = item.mode
                info.size = item.size
                try:
                    with item.source.open("rb") as stream:
                        archive.addfile(info, stream)
                except OSError as exc:
                    raise DistributionError(
                        f"cannot read catalogue file {relative!r}: {exc}"
                    ) from exc
    return raw.getvalue()


def _config_bytes(record: ReleaseRecord) -> bytes:
    """Render the OCI config blob for a release."""
    return _canonical_json(
        {
            "catalogue": record.catalogue,
            "version": record.version,
            "commit": record.commit,
        }
    )


def _write_blob(blobs_dir: Path, data: bytes) -> str:
    """Write a blob below ``blobs/sha256`` and return its digest."""
    digest = _digest(data)
    path = blobs_dir / digest.split(":", 1)[1]
    try:
        path.write_bytes(data)
    except OSError as exc:
        raise DistributionError(f"cannot write blob {digest}: {exc}") from exc
    return digest


def build_oci_layout(
    root: Path,
    record_json: bytes,
    signature: str,
    out_dir: Path,
) -> Path:
    """Write an OCI image layout holding a catalogue release.

    The manifest has an empty-ish config blob describing the release and three
    layers: the deterministic tree tar+gzip, the signed record bytes, and the
    base64 signature.

    Args:
        root: The catalogue root directory.
        record_json: The exact canonical JSON bytes that were signed.
        signature: The base64 signature over ``record_json``.
        out_dir: Directory to write the OCI layout into.

    Returns:
        ``out_dir``.

    Raises:
        DistributionError: If the record is invalid or the tree cannot be read.
    """
    record = _parse_record(record_json)
    config = _config_bytes(record)
    layers = [
        (TREE_MEDIA_TYPE, _tree_tar_gz(Path(root))),
        (RECORD_MEDIA_TYPE, bytes(record_json)),
        (SIGNATURE_MEDIA_TYPE, _signature_bytes(signature)),
    ]
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "artifactType": ARTIFACT_TYPE,
        "config": _descriptor(CONFIG_MEDIA_TYPE, config),
        "layers": [_descriptor(media_type, data) for media_type, data in layers],
    }
    manifest_bytes = _canonical_json(manifest)

    layout = Path(out_dir)
    blobs_dir = layout / "blobs" / "sha256"
    try:
        blobs_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DistributionError(f"cannot create OCI layout {layout}: {exc}") from exc
    _write_blob(blobs_dir, config)
    for _media_type, data in layers:
        _write_blob(blobs_dir, data)
    manifest_digest = _write_blob(blobs_dir, manifest_bytes)

    index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "mediaType": MANIFEST_MEDIA_TYPE,
                "digest": manifest_digest,
                "size": len(manifest_bytes),
            }
        ],
    }
    try:
        (layout / "oci-layout").write_bytes(
            _canonical_json({"imageLayoutVersion": "1.0.0"})
        )
        (layout / "index.json").write_bytes(_canonical_json(index))
    except OSError as exc:
        raise DistributionError(f"cannot write OCI layout {layout}: {exc}") from exc
    return layout


def _read_layout_manifest(layout: Path) -> tuple[bytes, dict[str, Any]]:
    """Read and validate the manifest named by a layout's index.json."""
    layout = Path(layout)
    try:
        index = json.loads((layout / "index.json").read_bytes())
    except (OSError, ValueError) as exc:
        raise DistributionError(f"cannot read OCI index {layout}: {exc}") from exc
    manifests = index.get("manifests") if isinstance(index, dict) else None
    if not isinstance(manifests, list) or not manifests:
        raise DistributionError(f"OCI index {layout} has no manifests")
    descriptor = manifests[0]
    _check_descriptor(descriptor, "index manifest")
    manifest_bytes = _read_blob(layout, descriptor["digest"])
    if len(manifest_bytes) != descriptor["size"]:
        raise DistributionError("OCI index manifest size does not match its blob")
    try:
        manifest = json.loads(manifest_bytes)
    except ValueError as exc:
        raise DistributionError(f"OCI manifest is not valid JSON: {exc}") from exc
    return manifest_bytes, manifest


def _check_descriptor(value: Any, where: str) -> dict[str, Any]:
    """Validate an OCI content descriptor."""
    if not isinstance(value, dict):
        raise DistributionError(f"{where}: expected a descriptor object")
    digest = value.get("digest")
    size = value.get("size")
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise DistributionError(f"{where}: invalid sha256 digest {digest!r}")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise DistributionError(f"{where}: invalid size {size!r}")
    media_type = value.get("mediaType")
    if media_type is not None and not isinstance(media_type, str):
        raise DistributionError(f"{where}: invalid mediaType")
    return value


def _manifest_descriptors(manifest: Any) -> list[dict[str, Any]]:
    """Validate an image manifest and return config plus layer descriptors."""
    if not isinstance(manifest, dict):
        raise DistributionError("OCI manifest: expected a JSON object")
    if manifest.get("schemaVersion") != 2:
        raise DistributionError("OCI manifest: schemaVersion must be 2")
    media_type = manifest.get("mediaType")
    if media_type is not None and media_type != MANIFEST_MEDIA_TYPE:
        raise DistributionError(f"OCI manifest: unsupported mediaType {media_type!r}")
    config = _check_descriptor(manifest.get("config"), "OCI manifest config")
    layers = manifest.get("layers")
    if not isinstance(layers, list):
        raise DistributionError("OCI manifest: layers must be a list")
    descriptors = [config]
    for index, layer in enumerate(layers):
        descriptors.append(_check_descriptor(layer, f"OCI manifest layers[{index}]"))
    return descriptors


def _read_blob(layout: Path, digest: str) -> bytes:
    """Read a blob from a layout and verify its digest."""
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise DistributionError(f"invalid sha256 digest {digest!r}")
    path = Path(layout) / "blobs" / "sha256" / digest.split(":", 1)[1]
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise DistributionError(f"cannot read blob {digest}: {exc}") from exc
    if _digest(data) != digest:
        raise DistributionError(f"blob {digest} does not match its digest")
    return data


def _blob_url(base: str, repository: str, digest: str) -> str:
    """Return the URL of a blob."""
    return f"{base}/v2/{repository}/blobs/{digest}"


def _manifest_url(base: str, repository: str, reference: str) -> str:
    """Return the URL of a manifest."""
    return f"{base}/v2/{repository}/manifests/{reference}"


def _fetch_blob(
    base: str,
    repository: str,
    descriptor: dict[str, Any],
) -> bytes:
    """Download a blob and verify its size and digest."""
    digest = descriptor["digest"]
    response = _request(
        "GET",
        _blob_url(base, repository, digest),
        follow_redirects=True,
    )
    data = response.content
    if len(data) != descriptor["size"]:
        raise DistributionError(
            f"blob {digest}: size mismatch: expected {descriptor['size']}, "
            f"got {len(data)}"
        )
    if _digest(data) != digest:
        raise DistributionError(f"blob {digest}: content does not match its digest")
    return data


def _ensure_blob(
    base: str,
    repository: str,
    digest: str,
    data: bytes,
) -> None:
    """Upload a blob unless the registry already has it."""
    if _digest(data) != digest:
        raise DistributionError(f"local blob does not match digest {digest}")
    head = _request(
        "HEAD",
        _blob_url(base, repository, digest),
        allowed=(200, 404),
    )
    if head.status_code == 200:
        return
    post = _request(
        "POST",
        f"{base}/v2/{repository}/blobs/uploads/",
        allowed=(201, 202),
    )
    location = post.headers.get("Location")
    if post.status_code == 201 and not location:
        # A 201 without an upload location claims the blob was stored, but the
        # POST carried no content.  Confirm it before believing it.
        head = _request(
            "HEAD",
            _blob_url(base, repository, digest),
            allowed=(200, 404),
        )
        if head.status_code != 200:
            raise DistributionError(
                f"registry reported blob {digest} uploaded but it is not available"
            )
        return
    if not location:
        raise DistributionError(
            f"registry did not return an upload location for {digest}"
        )
    _request(
        "PUT",
        _upload_url(base, location, digest),
        allowed=(200, 201, 204),
        data=data,
        headers={"Content-Type": "application/octet-stream"},
    )


def _get_manifest(
    base: str,
    repository: str,
    reference: str,
) -> tuple[bytes, dict[str, Any], str]:
    """Fetch a manifest and verify it when ``reference`` is a digest."""
    reference_path = _reference_path(reference)
    response = _request(
        "GET",
        _manifest_url(base, repository, reference_path),
        headers={"Accept": MANIFEST_MEDIA_TYPE},
    )
    data = response.content
    if _DIGEST_RE.fullmatch(reference) and _digest(data) != reference:
        raise DistributionError(
            f"manifest {reference}: content does not match its digest"
        )
    try:
        manifest = json.loads(data)
    except ValueError as exc:
        raise DistributionError(f"OCI manifest is not valid JSON: {exc}") from exc
    _manifest_descriptors(manifest)
    media_type = manifest.get("mediaType") or MANIFEST_MEDIA_TYPE
    return data, manifest, media_type


def _put_manifest(
    base: str,
    repository: str,
    tag: str,
    manifest_bytes: bytes,
    media_type: str,
) -> str:
    """Put manifest bytes under ``tag`` and return the manifest digest."""
    _request(
        "PUT",
        _manifest_url(base, repository, _tag_path(tag)),
        allowed=(200, 201, 204),
        data=manifest_bytes,
        headers={"Content-Type": media_type},
    )
    return _digest(manifest_bytes)


def push_oci(
    layout: Path,
    registry: str,
    repository: str,
    tag: str,
) -> str:
    """Push an OCI layout to a registry using the distribution API.

    Args:
        layout: The OCI image layout directory.
        registry: Registry base URL.
        repository: Repository path, e.g. ``acme/catalogue``.
        tag: Tag to create or update.

    Returns:
        The manifest digest, ``sha256:<hex>``.

    Raises:
        DistributionError: If the layout is invalid, the URL is not allowed,
            or the registry rejects an upload.
    """
    base = _registry_base(registry)
    repository_path = _repository_path(repository)
    manifest_bytes, manifest = _read_layout_manifest(Path(layout))
    descriptors = _manifest_descriptors(manifest)
    for descriptor in descriptors:
        data = _read_blob(Path(layout), descriptor["digest"])
        if len(data) != descriptor["size"]:
            raise DistributionError(
                f"blob {descriptor['digest']}: size does not match the manifest"
            )
        _ensure_blob(base, repository_path, descriptor["digest"], data)
    media_type = manifest.get("mediaType") or MANIFEST_MEDIA_TYPE
    return _put_manifest(base, repository_path, tag, manifest_bytes, media_type)


def _extract_tree_tar(data: bytes, dest: Path) -> None:
    """Validate and extract a tree tar+gzip layer.

    All members are validated before the first byte is written.  Only
    directories and regular files are accepted.

    Args:
        data: The gzip-compressed tar layer.
        dest: Directory to extract the tree into.

    Raises:
        DistributionError: If the layer is malformed or a member is unsafe.
    """
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = archive.getmembers()
            seen: set[str] = set()
            validated: list[tuple[tarfile.TarInfo, PurePosixPath]] = []
            for member in members:
                relative = _validate_member_name(member.name)
                key = relative.as_posix()
                if key in seen:
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: duplicate path"
                    )
                seen.add(key)
                if member.issym():
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: "
                        "symbolic links are not allowed"
                    )
                if member.islnk():
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: "
                        "hard links are not allowed"
                    )
                if member.isdev():
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: "
                        "device files are not allowed"
                    )
                if not member.isdir() and not member.isreg():
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: "
                        "special files are not allowed"
                    )
                validated.append((member, relative))

            dest.mkdir(parents=True, exist_ok=True)
            for member, relative in validated:
                target = _safe_target(dest, relative, member.name)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise DistributionError(
                        f"cannot read archive member {member.name!r}"
                    )
                try:
                    with source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)
                    target.chmod(0o755 if member.mode & 0o111 else 0o644)
                except OSError as exc:
                    raise DistributionError(
                        f"cannot extract archive member {member.name!r}: {exc}"
                    ) from exc
    except DistributionError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise DistributionError(f"cannot unpack tree layer: {exc}") from exc


def pull_oci(
    registry: str,
    repository: str,
    reference: str,
    dest: Path,
) -> ReleaseBundle:
    """Pull a catalogue artifact and unpack it.

    Every blob's size and sha256 are checked against its manifest descriptor
    before the tree is extracted.

    Args:
        registry: Registry base URL.
        repository: Repository path.
        reference: Tag or ``sha256:<hex>`` manifest digest.
        dest: Directory to extract into; the tree goes in ``dest/tree``.

    Returns:
        The extracted tree, signed record bytes and signature.

    Raises:
        DistributionError: If the URL is not allowed, a blob does not match
            its descriptor, or the artifact is not a catalogue release.
    """
    base = _registry_base(registry)
    repository_path = _repository_path(repository)
    _manifest_bytes, manifest, _media_type = _get_manifest(
        base, repository_path, reference
    )
    descriptors = _manifest_descriptors(manifest)
    layers = manifest["layers"]
    expected = [TREE_MEDIA_TYPE, RECORD_MEDIA_TYPE, SIGNATURE_MEDIA_TYPE]
    if len(layers) != len(expected):
        raise DistributionError(
            f"catalogue artifact must have {len(expected)} layers, "
            f"found {len(layers)}"
        )
    for index, (descriptor, media_type) in enumerate(zip(layers, expected)):
        if descriptor.get("mediaType") != media_type:
            raise DistributionError(
                f"catalogue artifact layer {index}: expected {media_type!r}, "
                f"found {descriptor.get('mediaType')!r}"
            )

    # The config is part of the artifact's identity; verify it even though
    # the record carries the same information.
    _fetch_blob(base, repository_path, descriptors[0])
    tree_data = _fetch_blob(base, repository_path, descriptors[1])
    record_json = _fetch_blob(base, repository_path, descriptors[2])
    signature_data = _fetch_blob(base, repository_path, descriptors[3])
    try:
        signature = signature_data.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise DistributionError(f"signature layer is not UTF-8 text: {exc}") from exc

    dest = Path(dest)
    tree = dest / "tree"
    _extract_tree_tar(tree_data, tree)
    return ReleaseBundle(tree=tree, record_json=record_json, signature=signature)


def copy_oci(
    src_registry: str,
    src_repo: str,
    reference: str,
    dst_registry: str,
    dst_repo: str,
    tag: str,
) -> str:
    """Copy an artifact between registries without changing its bytes.

    The manifest and every blob are fetched from the source, verified, and
    written to the destination unchanged, so the manifest digest is the same
    on both registries.

    Args:
        src_registry: Source registry base URL.
        src_repo: Source repository path.
        reference: Source tag or manifest digest.
        dst_registry: Destination registry base URL.
        dst_repo: Destination repository path.
        tag: Destination tag.

    Returns:
        The unchanged manifest digest.

    Raises:
        DistributionError: If a URL is not allowed, a blob does not verify, or
            an upload fails.
    """
    src_base = _registry_base(src_registry)
    src_repository = _repository_path(src_repo)
    dst_base = _registry_base(dst_registry)
    dst_repository = _repository_path(dst_repo)

    manifest_bytes, manifest, media_type = _get_manifest(
        src_base, src_repository, reference
    )
    descriptors = _manifest_descriptors(manifest)
    blobs = [
        (descriptor, _fetch_blob(src_base, src_repository, descriptor))
        for descriptor in descriptors
    ]
    for descriptor, data in blobs:
        _ensure_blob(dst_base, dst_repository, descriptor["digest"], data)
    return _put_manifest(dst_base, dst_repository, tag, manifest_bytes, media_type)
