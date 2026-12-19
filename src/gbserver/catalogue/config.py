#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The ``catalogues:`` list of a space.yaml."""

import re
from dataclasses import dataclass
from typing import Any, List, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, field_validator

from gbcommon.catalogue.overrides import is_valid_branch
from gbserver.catalogue.errors import CatalogueError

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_CREDENTIAL_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_PACKAGE_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?")
_REPOSITORY_SEGMENT_RE = re.compile(r"[a-z0-9]+([._-][a-z0-9]+)*")
#: Hosts a ``pypi+http`` pin and a plain-HTTP OCI registry may be on.
_LOCAL_HTTP_HOSTS = ("localhost", "127.0.0.1")

#: The reserved name of the default catalogue (the space's own ``steps/``,
#: ``base_uris`` and the builtins): no ``catalogues:`` entry may be keyed it,
#: and no record may name it.
DEFAULT_CATALOGUE = "gb"


def _is_uri(value: str) -> bool:
    """Whether a ``name`` or ``source`` is a URI (an alias may be one)."""
    return "://" in value and not any(
        c.isspace() or c == "\\" or ord(c) < 0x20 for c in value
    )


class CatalogueEntry(BaseModel):
    """One pinned catalogue of a space, or a development pin.

    A release pin gives ``version`` and ``commit``.  A development pin, which
    only a development server accepts, gives ``branch`` (the server serves
    the branch head, resolved once per build), or ``commit`` without
    ``version`` (a ``--with-step`` override); neither is verified.

    Attributes:
        name: The local key the entry is filed under: a local name, or the
            entry's source URI (an alias by source).  Empty when the key is
            the record's ``catalogue`` name (or, with ``catalogue`` empty
            too, is taken from the record when it is loaded).
        uri: ``file:///abs/path`` (development server only), ``git+https://...``,
            ``git+ssh://...``, ``git+file:///abs/path/to/bare.git``,
            ``git+http://...`` (loopback hosts only),
            ``pypi+https://<host>[:port]/<simple path>/<package>==<version>``
            (``pypi+http`` only on localhost and 127.0.0.1) or
            ``oci://<host>[:port]/<repository>@sha256:<hex>``.
        version: The pinned release version, ``x.y.z``.  Ignored for
            ``file://``; must equal a PyPI URI's version.
        commit: The pinned release commit, 40 lowercase hex.  Ignored for
            ``file://``.
        credential: The name of a space secret holding the git token of a
            private catalogue, an env-var-like name (``ACME_TOKEN``).  Empty
            for a public catalogue.  Ignored for ``file://``.
        digest: ``sha256:<hex>``.  For a PyPI pin, the sha256 of the wheel
            (required); for an OCI pin, the manifest digest, which the URI
            already holds (must match it when given).  Unused otherwise.
        branch: A branch of a git catalogue to follow (development pin);
            empty for a release pin.
        catalogue: The catalogue name the release record must have (the
            record's ``catalogue``); written by ``gb catalogue add``.  Empty
            for a development pin, or when the name is checked against
            ``name`` instead.
        source: The source repository the release record must name (the
            record's ``source``, a canonical git URI); written by
            ``gb catalogue add``.  Empty when the entry does not pin one.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = ""
    uri: str
    version: str = ""
    commit: str = ""
    credential: str = ""
    digest: str = ""
    branch: str = ""
    catalogue: str = ""
    source: str = ""

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if value and not _NAME_RE.fullmatch(value) and not _is_uri(value):
            raise ValueError(f"invalid catalogue name {value!r}")
        return value

    @field_validator("catalogue")
    @classmethod
    def _check_catalogue(cls, value: str) -> str:
        if value and not _NAME_RE.fullmatch(value):
            raise ValueError(f"invalid catalogue name {value!r}")
        return value

    @field_validator("source")
    @classmethod
    def _check_source(cls, value: str) -> str:
        if value and any(c.isspace() or c == "\\" or ord(c) < 0x20 for c in value):
            raise ValueError(f"invalid catalogue source {value!r}")
        return value

    @property
    def key(self) -> str:
        """The local key the entry is filed under: ``name``, else ``catalogue``.

        An entry with neither takes its key from its release record when the
        record is loaded (the record's ``catalogue`` name).
        """
        return self.name or self.catalogue

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        if value and not _VERSION_RE.fullmatch(value):
            raise ValueError(f"version must be x.y.z, got {value!r}")
        return value

    @field_validator("commit")
    @classmethod
    def _check_commit(cls, value: str) -> str:
        if value and not _COMMIT_RE.fullmatch(value):
            raise ValueError("commit must be 40 lowercase hex characters")
        return value

    @field_validator("digest")
    @classmethod
    def _check_digest(cls, value: str) -> str:
        if value and not _DIGEST_RE.fullmatch(value):
            raise ValueError("digest must be sha256: and 64 lowercase hex characters")
        return value

    @field_validator("credential")
    @classmethod
    def _check_credential(cls, value: str) -> str:
        if value and not _CREDENTIAL_RE.fullmatch(value):
            raise ValueError(
                f"credential must be an env-var-like name ([A-Z_][A-Z0-9_]*), "
                f"got {value!r}"
            )
        return value

    @field_validator("branch")
    @classmethod
    def _check_branch(cls, value: str) -> str:
        if value and not is_valid_branch(value):
            raise ValueError(f"invalid branch name {value!r}")
        return value

    @property
    def is_development_pin(self) -> bool:
        """Whether this git pin is served unverified (a branch, or a bare commit)."""
        return not self.is_file and (bool(self.branch) or not self.version)

    @property
    def is_file(self) -> bool:
        """Whether this is a ``file://`` (development, live) catalogue."""
        return self.uri.startswith("file:")

    @property
    def is_private(self) -> bool:
        """Whether this catalogue is fetched with the space's own credential."""
        return not self.is_file and bool(self.credential)

    @property
    def scheme(self) -> str:
        """The channel the catalogue comes through: ``file``, ``git``,
        ``pypi`` or ``oci`` (``""`` for an unknown scheme)."""
        return _channel(self.uri)

    @property
    def identity_uri(self) -> str:
        """The URI that names the catalogue, without the release it pins.

        A PyPI URI without ``==<version>``, an OCI URI without
        ``@<digest>``; any other URI unchanged.  Signers, approvers and record
        sources are configured for this URI.
        """
        if self.scheme in ("pypi", "oci"):
            try:
                return parse_bundle_uri(self.uri).identity
            except ValueError:
                # Refused when the pin is checked; matches nothing configured.
                return self.uri
        return self.uri

    @property
    def pin_digest(self) -> str:
        """The pinned ``sha256:<hex>``: an OCI URI's digest, else ``digest``."""
        if self.scheme == "oci" and "@" in self.uri:
            return self.uri.rsplit("@", 1)[1]
        return self.digest


def _channel(uri: str) -> str:
    scheme = uri.split(":", 1)[0].lower() if ":" in uri else ""
    if scheme == "file":
        return "file"
    if scheme.startswith("git+"):
        return "git"
    if scheme in ("pypi+https", "pypi+http"):
        return "pypi"
    if scheme == "oci":
        return "oci"
    return ""


@dataclass(frozen=True)
class BundlePin:
    """Where a PyPI or OCI pin is fetched from.

    Attributes:
        channel: ``pypi`` or ``oci``.
        host: The index or registry host, lowercased.
        base_url: The PEP 503 simple index URL (PyPI) or the registry base
            URL (OCI), ``https://`` unless the host is localhost or 127.0.0.1
            (always ``http://`` there for OCI, as the URI says for PyPI).
        name: The distribution name (PyPI) or the repository path (OCI).
        version: The version a PyPI URI names ("" for OCI).
        digest: The digest an OCI URI names ("" for PyPI).
        identity: The identity uri, rebuilt from the parsed parts, so it
            names what is fetched.
    """

    channel: str
    host: str
    base_url: str
    name: str
    version: str = ""
    digest: str = ""
    identity: str = ""


def parse_bundle_uri(uri: str) -> BundlePin:
    """Parse a ``pypi+http(s)://`` or ``oci://`` catalogue URI.

    Args:
        uri: The pin's ``uri``.

    Returns:
        The index or registry and what to fetch from it.

    Raises:
        ValueError: If the URI is malformed, uses plain HTTP for a host
            other than localhost or 127.0.0.1, or is an OCI URI without a
            digest.
    """
    channel = _channel(uri)
    if channel not in ("pypi", "oci"):
        raise ValueError(f"not a pypi or oci catalogue uri: {uri!r}")
    if any(c.isspace() or c == "\\" or ord(c) < 0x20 for c in uri):
        raise ValueError("a catalogue uri must not hold whitespace or backslashes")
    try:
        parts = urlsplit(uri)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"invalid catalogue uri: {exc}") from exc
    if not host:
        raise ValueError("a catalogue uri must name a host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("a catalogue uri must not hold user information")
    if parts.query or parts.fragment:
        raise ValueError("a catalogue uri must not have a query or fragment")
    netloc = host if ":" not in host else f"[{host}]"
    if port is not None:
        netloc += f":{port}"
    path = parts.path
    if "%" in path:
        raise ValueError("a catalogue uri path must not be percent-encoded")
    segments = path.split("/")[1:]
    if any(segment in ("", ".", "..") for segment in segments):
        raise ValueError(
            "a catalogue uri path must not hold empty, '.' or '..' segments"
        )
    if channel == "pypi":
        if parts.scheme.lower() == "pypi+http" and host not in _LOCAL_HTTP_HOSTS:
            raise ValueError("pypi+http is allowed only for localhost and 127.0.0.1")
        directory, _, last = path.rstrip("/").rpartition("/")
        if "=" in directory:
            raise ValueError(
                "a pypi catalogue uri must hold '==' only before the version"
            )
        package, sep, version = last.partition("==")
        if not sep:
            raise ValueError("a pypi catalogue uri must end in <package>==<version>")
        if not _PACKAGE_RE.fullmatch(package):
            raise ValueError(f"invalid package name {package!r}")
        if not _VERSION_RE.fullmatch(version):
            raise ValueError(f"version must be x.y.z, got {version!r}")
        http = "http" if parts.scheme.lower() == "pypi+http" else "https"
        return BundlePin(
            channel="pypi",
            host=host,
            base_url=f"{http}://{netloc}{directory}",
            name=package,
            version=version,
            identity=f"pypi+{http}://{netloc}{directory}/{package}",
        )
    repository, sep, digest = path.lstrip("/").rpartition("@")
    if not sep or not digest.startswith("sha256:"):
        raise ValueError("an oci catalogue must be pinned by digest")
    if not _DIGEST_RE.fullmatch(digest):
        raise ValueError(
            "an oci digest must be sha256: and 64 lowercase hex characters"
        )
    if ":" in repository.rsplit("/", 1)[-1]:
        raise ValueError("an oci catalogue must be pinned by digest")
    if not repository or not all(
        _REPOSITORY_SEGMENT_RE.fullmatch(segment) for segment in repository.split("/")
    ):
        raise ValueError(f"invalid oci repository {repository!r}")
    http = "http" if host in _LOCAL_HTTP_HOSTS else "https"
    return BundlePin(
        channel="oci",
        host=host,
        base_url=f"{http}://{netloc}",
        name=repository,
        digest=digest,
        identity=f"oci://{netloc}/{repository}",
    )


def check_bundle_pin(entry: CatalogueEntry) -> BundlePin:
    """Check a PyPI or OCI pin; return where it is fetched from.

    A PyPI pin needs ``digest`` (the wheel's sha256) and a ``version`` equal
    to its URI's; an OCI pin's ``digest``, when given, must equal its URI's.

    Raises:
        CatalogueError: If the pin is malformed.
    """

    def fail(reason: str) -> CatalogueError:
        return CatalogueError(
            entry.key or entry.uri, reason, entry.version, entry.commit
        )

    try:
        pin = parse_bundle_uri(entry.uri)
    except ValueError as exc:
        raise fail(str(exc)) from exc
    if pin.channel == "pypi":
        if not entry.digest:
            raise fail("a pypi catalogue must pin digest, the wheel's sha256")
        if entry.version and entry.version != pin.version:
            raise fail(
                f"version {entry.version} differs from the uri's version {pin.version}"
            )
    elif entry.digest and entry.digest != pin.digest:
        raise fail(f"digest {entry.digest} differs from the uri's digest {pin.digest}")
    return pin


def check_catalogue_key(
    key: str,
    space_name: str = "",
    version: Optional[str] = "",
    commit: Optional[str] = "",
    taken: bool = False,
) -> None:
    """Refuse a catalogue key that is reserved, or that another entry took.

    Args:
        key: The local key an entry is (or would be) filed under.
        space_name: The name of the space whose catalogues are loaded, for
            the message; empty when unknown.
        version: The pinned version, for the message.
        commit: The pinned commit, for the message.
        taken: Whether another entry of the space already holds the key.

    Raises:
        CatalogueError: When ``key`` is :data:`DEFAULT_CATALOGUE` (reserved
            for the default catalogue) or already taken; the message says how
            to alias the new entry instead.
    """
    if key == DEFAULT_CATALOGUE:
        raise CatalogueError(
            key,
            f"the catalogue name {DEFAULT_CATALOGUE!r} is reserved for the "
            "default catalogue",
            version,
            commit,
        )
    if taken:
        where = f"space {space_name}" if space_name else "this space"
        raise CatalogueError(
            key,
            f"catalogue name {key} is taken in {where}; alias the new one "
            "with name: <local> or name: <source uri>",
            version,
            commit,
        )


def check_record_identity(entry: CatalogueEntry, record: Any) -> None:
    """Check that a verified release ``record`` is a release of ``entry``.

    The record's ``catalogue`` name must equal the entry's ``catalogue`` when
    explicitly given, and, when the entry only provides a local ``name``, that
    ``name``: a local key that differs from the record's catalogue name must
    alias it explicitly, with ``catalogue: <record name>``.  An entry keyed by
    its source URI (``name`` a URI, no ``catalogue``) is not checked against
    the catalogue name.  The record's ``source``, when the entry pins one,
    must equal it (a record with no ``source``, schema v1, matches no entry
    that pins one); a source-keyed entry is checked the same way, against
    its key.

    Called where the record has been verified, on every channel, whatever
    local key the entry is filed under; an entry with neither ``catalogue``
    nor ``name`` takes its key from the record instead of being checked.

    Args:
        entry: The pin.
        record: The verified release record (``ReleaseRecord``-shaped: a
            ``catalogue`` name and, from schema v2, a ``source``).

    Raises:
        CatalogueError: When the record names another catalogue or source
            than the entry pins; the message says how to alias the catalogue
            when the entry is keyed by a local name.
    """
    catalogue = getattr(record, "catalogue", "")
    alias_source = not entry.catalogue and _is_uri(entry.name)
    name = entry.key or catalogue
    source = record.source
    if catalogue == DEFAULT_CATALOGUE:
        raise CatalogueError(
            name,
            f"the catalogue name {DEFAULT_CATALOGUE!r} is reserved for the "
            "default catalogue",
            entry.version,
            entry.commit,
        )
    if not entry.catalogue and entry.name and not alias_source:
        # A local name without ``catalogue`` must be the record's catalogue
        # name; an alias names the record's catalogue explicitly.
        if catalogue != entry.name:
            raise CatalogueError(
                name,
                f"record names catalogue {catalogue}, not {entry.name}; "
                f"to alias it, add catalogue: {catalogue}",
                entry.version,
                entry.commit,
            )
    if entry.catalogue and catalogue != entry.catalogue:
        reason = f"record names catalogue {catalogue}, not {entry.catalogue}"
        if entry.name and not alias_source:
            reason += f"; to alias it, add catalogue: {catalogue}"
        raise CatalogueError(name, reason, entry.version, entry.commit)
    pinned_source = entry.source or (entry.name if alias_source else "")
    if pinned_source and source != pinned_source:
        raise CatalogueError(
            name,
            f"record names source {source or 'no source'}, not {pinned_source}",
            entry.version,
            entry.commit,
        )


def parse_catalogue_entries(
    raw: Optional[List[Any]],
    development_server: Optional[bool] = None,
    space_name: str = "",
) -> List[CatalogueEntry]:
    """Validate a space.yaml ``catalogues:`` list.

    A git catalogue must pin both ``version`` and ``commit``, or give only
    ``branch``; keys (``name``, else ``catalogue``) must be unique and none
    may be the reserved ``gb``.  An entry with neither ``name`` nor
    ``catalogue`` is allowed here: it takes its key from its release record
    when the record is loaded, where the key is checked again.

    Args:
        raw: The list as loaded from YAML (None when absent).
        development_server: Whether the server reading the list is a
            development server; a branch pin is refused when False.  None
            (the CLI, which knows no server) does not check.
        space_name: The name of the space the list belongs to, for the
            duplicate-key message; empty when unknown.

    Returns:
        The entries, in order.

    Raises:
        CatalogueError: If an entry is malformed, its key is reserved or
            duplicate.
    """
    entries: List[CatalogueEntry] = []
    seen = set()
    for index, item in enumerate(raw or []):
        label = (
            str(item.get("name") or item.get("catalogue") or f"#{index}")
            if isinstance(item, dict)
            else f"#{index}"
        )
        try:
            entry = CatalogueEntry.model_validate(item)
        except ValueError as exc:
            raise CatalogueError(
                str(label), f"invalid catalogues entry: {exc}"
            ) from exc
        if entry.scheme in ("pypi", "oci") and not entry.branch:
            check_bundle_pin(entry)
        if entry.branch:
            if entry.scheme != "git":
                raise CatalogueError(
                    entry.key, "branch applies to git catalogues only"
                )
            if entry.version or entry.commit:
                raise CatalogueError(
                    entry.key,
                    "give either branch, or version and commit, not both",
                    entry.version,
                    entry.commit,
                )
            if development_server is False:
                raise CatalogueError(
                    entry.key,
                    f"branch pin {entry.branch!r} is accepted only by a "
                    "development server: a branch head is unreleased and unsigned",
                )
        elif not entry.is_file and not (entry.version and entry.commit):
            raise CatalogueError(
                entry.key,
                "a git catalogue must pin both version and commit, or a branch",
            )
        if entry.catalogue == DEFAULT_CATALOGUE:
            check_catalogue_key(
                entry.catalogue,
                space_name,
                entry.version,
                entry.commit,
            )
        if entry.key:
            check_catalogue_key(
                entry.key,
                space_name,
                version=entry.version,
                commit=entry.commit,
                taken=entry.key in seen,
            )
            seen.add(entry.key)
        entries.append(entry)
    return entries
