#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Open a pinned catalogue: fetch it, verify it, and say what steps it has."""

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Tuple
from urllib.parse import urlparse

from gbcommon.catalogue.approval import ApprovalError, verify_approval
from gbcommon.catalogue.contenthash import ContentHashError, step_content_hash
from gbcommon.catalogue.distribution import (
    APPROVAL_MEDIA_TYPE,
    RECORD_MEDIA_TYPE,
    DistributionError,
    HttpAccess,
    ReleaseBundle,
    fetch_wheel,
    list_referrers,
    manifest_digest,
    pull_oci,
    pull_referrer,
    unpack_wheel,
)
from gbcommon.catalogue.release import (
    ReleaseError,
    ReleaseRecord,
    StepRecord,
    build_release_record,
    discover_steps,
    load_catalogue,
    verify_tree,
)
from gbcommon.catalogue.signing import (
    SignatureError,
    TrustedSigner,
    verify_blob,
    verify_release,
)
from gbcommon.catalogue.source import same_source
from gbserver.catalogue.config import (
    BundlePin,
    CatalogueEntry,
    check_bundle_pin,
    check_record_identity,
    parse_bundle_uri,
)
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.settings import catalogue_settings
from gbserver.catalogue.store import (
    SHARED_SCOPE,
    CatalogueStore,
    FetchError,
    NoRecord,
    bundle_key,
    catalogue_host,
    fetch_git_files,
    fetch_git_record,
    is_loopback_host,
    space_scope,
)
from gbserver.types.deployment import (
    ApprovalSource,
    CatalogueMirrorConfig,
    CatalogueSignerConfig,
    GBServerDeploymentSettings,
    GitApprovalSource,
    GitRecordSource,
    OciApprovalSource,
    OciRecordSource,
    PypiRecordSource,
    RecordSource,
)
from gbserver.utils.git_auth import GitToken, host_slug
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: Lineage's value for a signer of a catalogue that was not released.
UNRELEASED = "unreleased"
#: Lineage's value for a signer under ``warn`` when verification failed.
UNVERIFIED = "unverified"
#: Lineage's value for verification that succeeded.
VERIFIED = "verified"
#: Lineage's value for verification that failed (served under ``warn``).
FAILED = "failed"
#: Lineage's value for verification under policy ``off``.
OFF = "off"
#: Lineage's ``approval`` values.
APPROVED = "approved"
APPROVAL_MISSING = "missing"
APPROVAL_FAILED = "failed"
APPROVAL_NOT_REQUIRED = "not-required"

#: The schemes a git catalogue pin may use; ``git+http`` is accepted only
#: for a loopback host (see :func:`gbserver.catalogue.store.is_loopback_host`).
_GIT_SCHEMES = ("git+https", "git+ssh", "git+file", "git+http")

#: The server env var prefix of a catalogue index's or registry's credential,
#: followed by ``git_auth.host_slug`` of its host.
ENV_VAR_CATALOGUE_CREDENTIAL_PREFIX = "GBSERVER_CATALOGUE_CREDENTIAL_"

#: Fetches the ``(record json, signature)`` of one candidate release record.
_RecordFetch = Callable[[], Tuple[bytes, str]]
#: Fetches approvals: the ``(approval json, signature)`` pairs found and the
#: errors of the ones that could not be read.
_ApprovalFetch = Callable[[], Tuple[List[Tuple[bytes, str]], List[str]]]


@dataclass(frozen=True)
class OpenCatalogue:
    """A catalogue ready to serve steps.

    Attributes:
        entry: The pin it was opened from.
        root: The directory holding the catalogue tree.
        record: The release record (None for a live ``file://`` catalogue).
        signer: The signer that verified the record; ``unreleased`` for a live
            catalogue, ``unverified`` when verification failed under ``warn``
            or was turned off by policy.
        errors: Verification failures (non-empty only under ``warn``).
        verification: ``verified``, ``failed`` (under ``warn``) or ``off``;
            empty for a live ``file://`` catalogue.
        record_source: A short description of the record source that was used
            (``""`` when none was).
        commit: The commit the tree was fetched at, for a development pin
            (the resolved branch head, or the pinned commit); empty otherwise.
        approval: ``approved``, ``missing`` or ``failed`` (the last two only
            under ``warn``) when the server requires approvals,
            ``not-required`` when it does not; empty for a live ``file://``
            catalogue.
        approver: The approver whose key verified the approval ("" if none).
        approval_source: A short description of the approval source used.
        location: The uri the tree was fetched from: a mirror location when
            one was used (the first allowed one when the tree was already in
            the store), else the pin's uri.
    """

    entry: CatalogueEntry
    root: Path
    record: Optional[ReleaseRecord]
    signer: str
    errors: Tuple[str, ...] = field(default=())
    verification: str = field(default="")
    record_source: str = field(default="")
    approval: str = field(default="")
    approver: str = field(default="")
    approval_source: str = field(default="")
    commit: str = field(default="")
    location: str = field(default="")

    @property
    def live(self) -> bool:
        """Whether this is a live ``file://`` catalogue, read at every lookup."""
        return self.record is None

    @property
    def unreleased(self) -> bool:
        """Whether this catalogue is served unsigned: ``file://`` or a development pin."""
        return self.record is None or self.signer == UNRELEASED

    def majors(self, name: str) -> List[int]:
        """The majors of step ``name`` this catalogue has, ascending."""
        if self.record is not None:
            return sorted(s.major for s in self.record.steps if s.name == name)
        return sorted(d.major for _, d in discover_steps(self.root) if d.name == name)

    def find_step(self, name: str, major: Optional[int]) -> Optional[StepRecord]:
        """The step ``name@major`` (the highest major when None), or None."""
        majors = self.majors(name)
        if major is None:
            major = majors[-1] if majors else None
        if major is None or major not in majors:
            return None
        if self.record is not None:
            return self.record.step(name, major)
        return self._live_step(name, major)

    def _live_step(self, name: str, major: int) -> StepRecord:
        manifest = load_catalogue(self.root)
        for step_dir, definition in discover_steps(self.root):
            if definition.name == name and definition.major == major:
                images = manifest.images.get(step_dir, ())
                try:
                    digest = step_content_hash(
                        self.root, step_dir, definition.shared_files, images
                    )
                except ContentHashError as exc:
                    raise CatalogueError(
                        self.entry.key or self.entry.uri,
                        f"cannot hash step {name}@{major}: {exc}",
                    ) from exc
                return StepRecord(name, major, step_dir, digest, tuple(images))
        raise CatalogueError(
            self.entry.key or self.entry.uri, f"step {name}@{major} vanished"
        )


@dataclass(frozen=True)
class CatalogueRecord:
    """The record phase's result: a catalogue's verified release metadata.

    The record phase fetches and verifies what the pin says about the release
    (record source, signature, version, commit, approval); it does not fetch
    the catalogue tree, except for a live ``file://`` catalogue, a development
    pin and policy ``off``, where the tree is the record.

    Attributes:
        entry: The pin it was opened from.
        record: The release record, or None: a live catalogue has none, and
            under ``warn`` a release that did not verify one has none (the
            tree phase then builds it from the tree).
        signer: As :attr:`OpenCatalogue.signer`.
        errors: Verification failures (non-empty only under ``warn``).
        verification: ``verified``, ``failed`` (under ``warn``) or ``off``.
        record_source: A short description of the record source used.
        approval: As :attr:`OpenCatalogue.approval`.
        approver: As :attr:`OpenCatalogue.approver`.
        approval_source: As :attr:`OpenCatalogue.approval_source`.
        commit: The commit the tree phase serves: the pin's commit, or the
            branch head resolved for a development pin.
        key: The tree's key in the store (a git commit, or a bundle's
            ``sha256-<hex>``).
        cache_uri: The uri the record and tree results are cached under.
        source: The release record's signed source, when it has one (``""``
            for a v1 record).
        root: The tree, when the record phase had to read it (live, policy
            ``off``, development pins, and installed bundles); None when the
            tree phase fetches it.
        check_tree: Whether the tree phase must verify the tree against
            ``record``.
        location: The uri the tree was fetched from, when the record phase
            fetched it (policy ``off`` and development pins); else ``""``.
    """

    entry: CatalogueEntry
    record: Optional[ReleaseRecord]
    signer: str
    errors: Tuple[str, ...] = field(default=())
    verification: str = field(default="")
    record_source: str = field(default="")
    approval: str = field(default="")
    approver: str = field(default="")
    approval_source: str = field(default="")
    commit: str = field(default="")
    key: str = field(default="")
    cache_uri: str = field(default="")
    source: str = field(default="")
    root: Optional[Path] = field(default=None)
    check_tree: bool = field(default=False)
    location: str = field(default="")


@dataclass(frozen=True)
class _ScopedSigner(TrustedSigner):
    """A trusted signer or approver and the release sources it may sign.

    Attributes:
        sources: The configured source URIs; empty means any source.
    """

    sources: Tuple[str, ...] = ()


def _signers_for_source(
    signers: List[TrustedSigner], source: str
) -> List[TrustedSigner]:
    """The signers whose ``sources`` include ``source`` (or are empty)."""
    return [
        signer
        for signer in signers
        if not getattr(signer, "sources", ())
        or any(same_source(scope, source) for scope in signer.sources)
    ]


def _no_source_error() -> str:
    """The error of a release record that names no source (A7)."""
    return (
        "release record names no source (schema gb-release-record/v1); "
        "re-release it with gb catalogue release --source"
    )


def _signers_fingerprint(signers: List[TrustedSigner]) -> str:
    digest = hashlib.sha256()
    for signer in signers:
        digest.update(signer.name.encode() + b"\0" + signer.public_key_pem + b"\0")
        for source in getattr(signer, "sources", ()):
            digest.update(b"source\0" + source.encode() + b"\0")
    return digest.hexdigest()


def _sources_fingerprint(sources: List[RecordSource]) -> str:
    """The fingerprint of a configured source list (a change re-verifies)."""
    canonical = json.dumps(
        [source.model_dump() for source in sources], sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _approvals_fingerprint(
    required: bool, approvers: List[TrustedSigner], sources: List[ApprovalSource]
) -> str:
    """The fingerprint of the approval settings (a change re-verifies)."""
    canonical = json.dumps(
        {
            "required": required,
            "approvers": _signers_fingerprint(approvers),
            "sources": [source.model_dump() for source in sources],
        },
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _describe_source(source: "RecordSource | ApprovalSource") -> str:
    """A short, stable description of a record or approval source, for errors
    and lineage."""
    if isinstance(source, (OciRecordSource, OciApprovalSource)):
        return f"oci {source.registry}/{source.repository}"
    if isinstance(source, PypiRecordSource):
        return f"pypi {source.package} at {source.index}"
    if source.path:
        return f"git {source.uri}/{source.path}"
    return f"git {source.uri}"


def _source_host(source: "RecordSource | ApprovalSource") -> str:
    """The host a record or approval source is reached on (``git+file`` is
    localhost)."""
    if isinstance(source, (OciRecordSource, OciApprovalSource)):
        return (urlparse(source.registry).hostname or "").lower()
    if isinstance(source, PypiRecordSource):
        return (urlparse(source.index).hostname or "").lower()
    return catalogue_host(source.uri)


def _verifying_key(blob: bytes, signature: str, signers: List[TrustedSigner]) -> bytes:
    """The public key of the first signer whose key verifies ``blob``.

    The same signer :func:`verify_release` names (it tries them in order).
    """
    for signer in signers:
        try:
            verify_blob(blob, signature, signer.public_key_pem)
        except SignatureError:
            continue
        return signer.public_key_pem
    raise SignatureError("no trusted signer verified the release record")


class CatalogueResolver:
    """Fetch, verify and open the catalogues a space pins."""

    def __init__(
        self,
        settings: Optional[GBServerDeploymentSettings] = None,
        secrets: Optional[Mapping[str, str]] = None,
        space_name: str = "",
    ) -> None:
        """Create a resolver.

        Args:
            settings: The server settings; the server's own when None.
            secrets: The space's secrets, for a private catalogue's
                ``credential``.  Must not hold a user's secrets.
            space_name: The space whose catalogues are resolved; the trees it
                fetches with its own credential are stored under a scope of
                its own, used by no other space.
        """
        self._settings = settings
        self._secrets = secrets or {}
        self._space_name = space_name or ""

    @property
    def settings(self) -> GBServerDeploymentSettings:
        """The settings in force."""
        return self._settings or catalogue_settings()

    @property
    def space_name(self) -> str:
        """The name of the space whose catalogues this resolver opens."""
        return self._space_name

    def store(self) -> CatalogueStore:
        """The catalogue store of the settings."""
        configured = self.settings.catalogue_store_dir
        if configured:
            return CatalogueStore(Path(configured))
        data_dir = os.environ.get("GBSERVER_DATA_DIR") or str(Path.home() / ".gbserver")
        return CatalogueStore(Path(data_dir) / "catalogues")

    def _signers(self, entry: CatalogueEntry) -> List[TrustedSigner]:
        return self._load_keys(entry, self.settings.catalogue_trusted_signers, "signer")

    def _approvers(self, entry: CatalogueEntry) -> List[TrustedSigner]:
        """The approvers that may approve releases of the pin's uri."""
        return self._load_keys(entry, self.settings.catalogue_approvers, "approver")

    def _load_keys(
        self,
        entry: CatalogueEntry,
        configs: List[CatalogueSignerConfig],
        role: str,
    ) -> List[TrustedSigner]:
        signers = []
        for cfg in configs:
            # A signer may be limited to catalogue uris; match on the
            # identity uri, never on the space's local name for the catalogue.
            if cfg.catalogues and entry.identity_uri not in cfg.catalogues:
                continue
            try:
                pem = Path(cfg.public_key_file).read_bytes()
            except OSError as exc:
                raise CatalogueError(
                    entry.key or entry.uri,
                    f"cannot read the public key of {role} {cfg.name!r}: {exc}",
                    entry.version,
                    entry.commit,
                ) from exc
            signers.append(
                _ScopedSigner(
                    name=cfg.name, public_key_pem=pem, sources=tuple(cfg.sources)
                )
            )
        return signers

    def _record_sources(self, entry: CatalogueEntry) -> List[RecordSource]:
        """The configured record sources of the pin's identity uri, in order."""
        for config in self.settings.catalogue_record_sources:
            if config.uri == entry.identity_uri:
                return list(config.sources)
        return []

    def _approval_sources(self, entry: CatalogueEntry) -> List[ApprovalSource]:
        """The configured approval sources of the pin's identity uri, in order."""
        for config in self.settings.catalogue_record_sources:
            if config.uri == entry.identity_uri:
                return list(config.approval_sources)
        return []

    def _scope(self, entry: CatalogueEntry) -> str:
        """The store scope the catalogue's trees live under.

        A public catalogue's trees are shared by every space; a private one's
        are kept under this space's own scope, read by no other space.
        """
        if entry.is_private:
            if not self._space_name:
                # Without a space name every space would share one scope.
                raise CatalogueError(
                    entry.key or entry.uri,
                    "a private catalogue needs the space's name to scope its store",
                    entry.version,
                    entry.commit,
                )
            return space_scope(self._space_name)
        return SHARED_SCOPE

    def _credential(self, entry: CatalogueEntry) -> Optional[GitToken]:
        """The token of a private catalogue's credential secret, or None.

        Raises:
            CatalogueError: If the entry names a credential the space does not
                have.  The error names the catalogue and the secret's name,
                never the secret's value.
        """
        if not entry.credential:
            return None
        value = self._secrets.get(entry.credential, "")
        if not value:
            raise CatalogueError(
                entry.key or entry.uri,
                f"the space has no secret {entry.credential!r} for the "
                "catalogue's 'credential'",
                entry.version,
                entry.commit,
            )
        return GitToken(label=f"secret:{entry.credential}", token=value)

    def _mirror(self, entry: CatalogueEntry) -> Optional[CatalogueMirrorConfig]:
        """The mirror whose source is the pin's repo, if any.

        A private pin is never mirrored: its credential is good for its own
        host only, so its tree is fetched from its own uri.
        """
        if entry.is_private:
            return None
        for mirror in self.settings.catalogue_mirrors:
            if same_source(entry.uri, mirror.source):
                return mirror
        return None

    def _fetch_tree(
        self,
        entry: CatalogueEntry,
        commit: str,
        scope: str,
        credential: Optional[GitToken],
        record: Optional[ReleaseRecord] = None,
    ) -> str:
        """Fetch the tree of ``commit`` into the store; its location.

        A mirrored pin (one whose repo a ``catalogue_mirrors`` entry names)
        is fetched only from the mirror's locations, in order: a location
        whose host is not allowed is skipped without network, the next is
        tried when one fails, and when none is left the error names them
        all.  The tree is stored under the pin's own uri either way, and a
        mirror location is fetched with the public rule for its host (a
        private pin is never mirrored, so no space secret is used).

        A location of the pin's own scheme (git) is fetched by the pinned
        commit.  A location of another scheme (a PyPI or OCI mirror) is
        fetched by the pin's version instead, and accepted only when the
        signed release record it carries names the pinned commit and the
        tree matches that record; a pin digest, when given, must match too.
        Signers, record sources, approvals and the store key stay the pin's.

        Args:
            entry: The pin.
            commit: The commit whose tree is fetched.
            scope: The store scope.
            credential: The pin's own credential (never used for a mirror).
            record: The record the record phase verified, for a cross-scheme
                mirror whose artifact carries no record of its own (a
                tree-only OCI artifact).

        Returns:
            The uri the tree was fetched from: the mirror location that
            served it, "" when the tree was already in the store (no
            location was used), or the pin's own uri when no mirror matches.

        Raises:
            FetchError: When the tree cannot be fetched; for a mirrored pin
                the message names every location tried.
        """
        store = self.store()
        mirror = self._mirror(entry)
        if mirror is None:
            store.fetch(entry.uri, commit, scope, credential)
            return entry.uri
        if store.has_tree(entry.uri, commit, scope):
            # The tree is already stored: no mirror location served it.
            return ""
        allowed = {h.lower() for h in self.settings.catalogue_allowed_hosts}
        tried: List[str] = []
        for location in mirror.locations:
            # Refused before any network access, like the pin's own host.
            host = catalogue_host(location)
            if host not in allowed:
                tried.append(
                    f"{location}: host {host or '(none)'!r} is not in "
                    "catalogue_allowed_hosts"
                )
                continue
            channel = self._location_channel(location)
            if channel == "git":
                try:
                    store.fetch(entry.uri, commit, scope, None, locations=[location])
                except FetchError as exc:
                    tried.append(f"{location}: {exc}")
                    continue
                return location
            if channel in ("pypi", "oci"):
                try:
                    self._fetch_bundle_mirror(entry, location, commit, scope, record)
                except FetchError as exc:
                    tried.append(f"{location}: {exc}")
                    continue
                return location
            tried.append(
                f"{location}: unsupported mirror scheme "
                f"{location.split(':', 1)[0]!r}"
            )
        raise FetchError(
            f"no allowed location for {entry.uri}: tried {'; '.join(tried)}"
        )

    @staticmethod
    def _location_channel(location: str) -> str:
        """The channel a mirror location names: ``git``, ``pypi`` or ``oci``."""
        scheme = location.split(":", 1)[0].lower() if ":" in location else ""
        if scheme.startswith("git+"):
            return "git"
        if scheme in ("pypi+https", "pypi+http"):
            return "pypi"
        if scheme == "oci":
            return "oci"
        return ""

    @classmethod
    def _bundle_mirror_pin(cls, location: str, version: str) -> BundlePin:
        """Parse a cross-scheme mirror location into what to fetch by version.

        A PyPI location names the package, like a pin's identity uri; an OCI
        location names the repository.  The version is appended for a PyPI
        location (to parse it) and used as the tag for an OCI one.

        Raises:
            FetchError: If the location does not name a usable target.
        """
        channel = cls._location_channel(location)
        try:
            if channel == "pypi":
                return parse_bundle_uri(f"{location}=={version}")
            # An OCI identity uri has no digest; parse it with a placeholder
            # one, which is not used: the version is the tag.
            return parse_bundle_uri(f"{location}@sha256:{'0' * 64}")
        except ValueError as exc:
            raise FetchError(f"not a usable {channel} mirror location: {exc}") from exc

    def _fetch_bundle_mirror(
        self,
        entry: CatalogueEntry,
        location: str,
        commit: str,
        scope: str,
        record: Optional[ReleaseRecord] = None,
    ) -> None:
        """Fetch a git pin's tree from a PyPI or OCI mirror, by its version.

        The bundle is fetched by the pin's version rather than its commit.
        Its signed release record must name the pinned commit and be signed
        by the pin's signers, and the tree must match that record.  A bundle
        that carries no record of its own (a tree-only OCI artifact) is
        checked against ``record``, the one the record phase verified.  A pin
        digest, when given, must match the fetched wheel or manifest too.
        The tree is installed under the pin's own uri and commit.

        Raises:
            FetchError: If the bundle cannot be fetched, does not verify, or
                names another commit.
        """
        store = self.store()
        if store.has_tree(entry.uri, commit, scope):
            return
        pin = self._bundle_mirror_pin(location, entry.version)
        access = self._http_access(None, pin.host)
        work = Path(tempfile.mkdtemp(prefix="gb-mirror-"))
        try:
            try:
                if pin.channel == "pypi":
                    wheel = fetch_wheel(
                        pin.base_url,
                        pin.name,
                        entry.version,
                        work / "download",
                        expected_sha256=entry.pin_digest,
                        access=access,
                    )
                    bundle = unpack_wheel(wheel, work / "unpacked")
                else:
                    bundle = pull_oci(
                        pin.base_url, pin.name, entry.version, work, access=access
                    )
                    if entry.pin_digest:
                        actual = manifest_digest(
                            pin.base_url, pin.name, entry.version, access=access
                        )
                        if actual != entry.pin_digest:
                            raise FetchError(
                                f"manifest digest is {actual}, "
                                f"pinned {entry.pin_digest}"
                            )
            except DistributionError as exc:
                raise FetchError(f"cannot fetch: {exc}") from exc
            self._check_mirror_bundle(entry, pin, bundle, location, record)
            store.install_tree(entry.uri, commit, bundle.tree, scope)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _check_mirror_bundle(
        self,
        entry: CatalogueEntry,
        pin: BundlePin,
        bundle: ReleaseBundle,
        location: str,
        record: Optional[ReleaseRecord] = None,
    ) -> None:
        """Check that a cross-scheme mirror's bundle is the pinned release.

        Under policy ``off`` a cross-scheme mirror is not used at all: a git
        fetch by commit keeps the object-hash guarantee, a bundle fetched by
        version does not.  Under any other policy the record the bundle
        carries must verify with the pin's signers, and must name the pin's
        version and commit, and the tree must match it.  A bundle that
        carries no record of its own is checked against ``record``, the one
        the record phase verified.

        Raises:
            FetchError: If the bundle is not the pin's release, or if a
                cross-scheme mirror is offered under policy ``off``.
        """
        if self.settings.catalogue_policy == "off":
            raise FetchError(
                f"cross-scheme mirror {location} needs a verified release "
                "record; it is not used under catalogue policy off"
            )
        if bundle.record_json:
            signers = self._signers(entry)
            if not signers:
                raise FetchError("no trusted signers are configured")
            errors, signer, record, _verified = self._check_record(
                entry, bundle.record_json, bundle.signature, signers
            )
            if errors or signer is None or record is None:
                raise FetchError(
                    "; ".join(errors) or "the bundle carries no signed release record"
                )
            package_error = self._package_error(pin, record)
            if package_error:
                raise FetchError(package_error)
        elif record is None:
            raise FetchError("the bundle carries no signed release record")
        try:
            verify_tree(bundle.tree, record)
        except ReleaseError as exc:
            raise FetchError(str(exc)) from exc

    def open(self, entry: CatalogueEntry, override: bool = False) -> OpenCatalogue:
        """Open a pinned catalogue: read its record, then fetch its tree.

        Equivalent to :meth:`open_tree` of :meth:`open_record`.  Prefer the
        two phases separately when the tree is not needed (space load, or a
        build that does not use this catalogue).

        Args:
            entry: The pin.
            override: Whether the entry is a build's ``--with-step`` override:
                a git override is fetched anonymously and stored under the
                space's own scope.

        Returns:
            The catalogue, ready to serve.

        Raises:
            CatalogueError: If it is refused, cannot be fetched, or does not
                verify under policy ``fail``.
        """
        return self.open_tree(
            self.open_record(entry, override=override), override=override
        )

    def open_record(
        self, entry: CatalogueEntry, override: bool = False
    ) -> CatalogueRecord:
        """Read and verify a pin's release record; fetch no tree unless needed.

        A release pin is verified from its configured record sources, without
        fetching the catalogue tree.  A live ``file://`` catalogue, a
        development pin (a branch or a bare commit) and policy ``off`` need the
        tree itself, and fetch it here.  The record's identity (catalogue name
        and source) is checked against the entry even when the record itself
        comes from the cache: the cache is keyed by uri, version and commit,
        not by the names the entry claims.

        Args:
            entry: The pin.
            override: Whether the entry is a build's ``--with-step`` override
                (fetched anonymously).

        Returns:
            The record phase's result.

        Raises:
            CatalogueError: If it is refused, cannot be fetched, or does not
                verify under policy ``fail``.
        """
        scheme = entry.uri.split(":", 1)[0]
        if entry.is_file:
            return self._record_file(entry)
        if entry.scheme in ("pypi", "oci"):
            rec = self._record_bundle(entry)
        else:
            if scheme not in _GIT_SCHEMES:
                raise CatalogueError(
                    entry.key or entry.uri,
                    f"unsupported catalogue uri {entry.uri!r}",
                    entry.version,
                    entry.commit,
                )
            if scheme == "git+http" and not is_loopback_host(
                catalogue_host(entry.uri)
            ):
                raise CatalogueError(
                    entry.key or entry.uri,
                    "git+http is allowed only for loopback hosts",
                    entry.version,
                    entry.commit,
                )
            if entry.is_development_pin or override:
                return self._record_development_pin(entry, override)
            rec = self._record_git(entry)
        # A record read from the cache was verified, but against the pin it
        # was cached under: its identity (catalogue name and source) must be
        # re-checked against this entry, like a freshly verified one is.
        if rec.record is not None and rec.signer not in (UNVERIFIED, UNRELEASED):
            check_record_identity(entry, rec.record)
        return rec

    def open_tree(
        self, rec: CatalogueRecord, override: bool = False
    ) -> OpenCatalogue:
        """Fetch a catalogue's tree and verify it against its record.

        The tree is fetched at the commit the record phase settled on (a git
        release pin, or a branch head).  Its content is checked against the
        record at most once per tree: a passing check is cached in the store,
        keyed by the record it was checked against.  A missing or damaged
        tree raises :class:`CatalogueError` here, so only a build that
        resolves a step from the catalogue is affected.

        Args:
            rec: The record phase's result.
            override: Whether the entry is a ``--with-step`` override (the
                record phase already fetched a development override).

        Returns:
            The catalogue, ready to serve.

        Raises:
            CatalogueError: If the tree cannot be fetched or does not match
                the record (the latter only outside policy ``warn``).
        """
        entry = rec.entry
        if entry.is_file:
            return OpenCatalogue(entry, rec.root, None, UNRELEASED, location=entry.uri)
        record = rec.record
        errors = list(rec.errors)
        root = rec.root
        location = rec.location
        if root is None:
            store = self.store()
            scope = self._scope(entry)
            credential = self._credential(entry)
            try:
                location = self._fetch_tree(
                    entry, rec.commit, scope, credential, record=record
                )
            except FetchError as exc:
                raise CatalogueError(
                    entry.name,
                    f"cannot fetch: {exc}",
                    entry.version,
                    entry.commit,
                ) from exc
            root = store.tree_dir(entry.uri, rec.commit, scope)
        record_errors = rec.verification == FAILED
        tree_errors: List[str] = []
        if rec.check_tree and record is not None:
            tree_errors = self._verify_tree_cached(entry, rec, root, record)
            if tree_errors and self.settings.catalogue_policy != "warn":
                raise CatalogueError(
                    entry.name,
                    "; ".join(tree_errors),
                    entry.version,
                    entry.commit,
                )
            for error in tree_errors:
                logger.warning(
                    "catalogue %s %s@%s tree fails verification, continuing "
                    "under policy warn: %s",
                    entry.name,
                    entry.version,
                    rec.commit,
                    error,
                )
        errors.extend(tree_errors)
        if record is None:
            # Only reachable under policy warn: serve what the tree says.
            try:
                record = build_release_record(root, rec.commit)
            except ReleaseError as exc:
                errors.append(f"cannot read the catalogue tree: {exc}")
        signer = rec.signer
        verification = rec.verification
        if record_errors or tree_errors:
            signer = UNVERIFIED
            verification = FAILED
        commit = rec.commit if entry.is_development_pin else ""
        return OpenCatalogue(
            entry,
            root,
            record,
            signer,
            tuple(errors),
            verification=verification,
            record_source=rec.record_source,
            approval=rec.approval,
            approver=rec.approver,
            approval_source=rec.approval_source,
            commit=commit,
            location=location,
        )

    def _verify_tree_cached(
        self,
        entry: CatalogueEntry,
        rec: CatalogueRecord,
        root: Path,
        record: ReleaseRecord,
    ) -> List[str]:
        """Verify a tree against ``record``, unless a matching check is cached.

        Returns:
            The verification errors (empty when the tree matches).
        """
        store = self.store()
        scope = self._scope(entry)
        digest = hashlib.sha256(record.to_canonical_json()).hexdigest()
        cached = store.read_tree(rec.cache_uri, rec.key, entry.version, scope)
        if cached is not None and cached.get("record_sha256") == digest:
            return []
        try:
            verify_tree(root, record)
        except ReleaseError as exc:
            return [str(exc)]
        store.write_tree(
            rec.cache_uri, rec.key, entry.version, {"record_sha256": digest}, scope
        )
        return []

    def _record_development_pin(
        self, entry: CatalogueEntry, override: bool = False
    ) -> CatalogueRecord:
        """Open a branch pin, or a commit pinned without a version.

        The host allowlist, the credential and the store scope apply as for a
        release pin.  A branch is resolved to its head commit; that commit is
        fetched into the store like a pinned one.  No record source is read
        and no signature is checked: the tree itself is the record, and
        lineage names the signer ``unreleased``.

        A ``--with-step`` override (``override``) is fetched anonymously: any
        build submitter chooses its uri, so neither the server's service
        token nor a space secret may be used to read it.  Its tree is kept
        under the space's own scope, never the shared one.
        """

        def fail(reason: str, commit: str = "") -> CatalogueError:
            what = f"branch {entry.branch!r}: " if entry.branch else ""
            return CatalogueError(entry.key or entry.uri, what + reason, "", commit or entry.commit)

        if not self.settings.development_server:
            raise fail(
                "branch and unreleased commit pins are accepted only by a "
                "development server"
            )
        if self.settings.catalogue_require_approval:
            raise fail(
                "branch and unreleased commit pins cannot be used when this "
                "server requires approvals"
            )
        host = catalogue_host(entry.uri)
        allowed = {h.lower() for h in self.settings.catalogue_allowed_hosts}
        if host not in allowed:
            raise fail(f"host {host or '(none)'!r} is not in catalogue_allowed_hosts")
        store = self.store()
        if override:
            # A build without a space uses the scope of the empty space name,
            # which no named space shares.
            scope, credential = space_scope(self._space_name), None
        else:
            scope, credential = self._scope(entry), self._credential(entry)
        commit = entry.commit
        # A branch pin that carries a commit was recorded by an earlier run of
        # the build: a restart serves that commit, not the branch's new head.
        if entry.branch and not commit:
            try:
                commit = store.resolve_branch(
                    entry.uri, entry.branch, credential, anonymous=override
                )
            except FetchError as exc:
                raise fail(f"cannot resolve the branch head: {exc}") from exc
        try:
            store.fetch(entry.uri, commit, scope, credential, anonymous=override)
        except FetchError as exc:
            raise fail(f"cannot fetch: {exc}", commit) from exc
        root = store.tree_dir(entry.uri, commit, scope)
        try:
            record = build_release_record(root, commit)
        except ReleaseError as exc:
            raise fail(f"cannot read the catalogue tree: {exc}", commit) from exc
        return CatalogueRecord(
            entry,
            record,
            UNRELEASED,
            commit=commit,
            key=commit,
            cache_uri=entry.uri,
            root=root,
            location=entry.uri,
        )

    def _record_file(self, entry: CatalogueEntry) -> CatalogueRecord:
        if self.settings.catalogue_require_approval:
            raise CatalogueError(
                entry.key or entry.uri,
                "file:// catalogues cannot be used when this server requires "
                "approvals",
                entry.version,
                entry.commit,
            )
        if not self.settings.development_server:
            raise CatalogueError(
                entry.key or entry.uri,
                "file:// catalogues are accepted only by a development server",
                entry.version,
                entry.commit,
            )
        from urllib.parse import unquote, urlparse

        root = Path(unquote(urlparse(entry.uri).path))
        if not root.is_absolute() or not (root / "catalogue.yaml").is_file():
            raise CatalogueError(
                entry.key or entry.uri, f"no catalogue.yaml at {root}", entry.version, entry.commit
            )
        return CatalogueRecord(entry, None, UNRELEASED, root=root)

    def _record_git(self, entry: CatalogueEntry) -> CatalogueRecord:
        def fail(reason: str) -> CatalogueError:
            return CatalogueError(entry.key or entry.uri, reason, entry.version, entry.commit)

        host = catalogue_host(entry.uri)
        allowed = {h.lower() for h in self.settings.catalogue_allowed_hosts}
        # A mirrored pin is never fetched from its own uri, so its own host
        # is never reached: the mirror's locations are checked instead, by
        # the tree fetch.
        if self._mirror(entry) is None and host not in allowed:
            raise fail(f"host {host or '(none)'!r} is not in catalogue_allowed_hosts")
        policy = self.settings.catalogue_policy
        sources = [] if policy == "off" else self._record_sources(entry)
        for source in sources:
            # Refused before any network access, like the catalogue host.
            source_host = _source_host(source)
            if source_host not in allowed:
                raise fail(
                    f"record source host {source_host or '(none)'!r} is not in "
                    "catalogue_allowed_hosts"
                )
        require_approval = policy != "off" and self.settings.catalogue_require_approval
        approval_sources = self._approval_sources(entry) if require_approval else []
        for approval_source in approval_sources:
            # Refused before any network access, like the record sources.
            source_host = _source_host(approval_source)
            if source_host not in allowed:
                raise fail(
                    f"approval source host {source_host or '(none)'!r} is not in "
                    "catalogue_allowed_hosts"
                )
        store = self.store()
        scope = self._scope(entry)
        # Only the secret's presence is checked here: a private catalogue's
        # tree is fetched by the tree phase, and its record sources never use
        # its credential.
        credential = self._credential(entry)
        if policy == "off":
            # Nothing is fetched or verified: the tree is the record, so it
            # is fetched eagerly.
            try:
                location = self._fetch_tree(entry, entry.commit, scope, credential)
            except FetchError as exc:
                raise fail(f"cannot fetch: {exc}") from exc
            root = store.tree_dir(entry.uri, entry.commit, scope)
            try:
                record = build_release_record(root, entry.commit)
            except ReleaseError as exc:
                raise fail(f"cannot read the catalogue tree: {exc}") from exc
            check_record_identity(entry, record)
            return CatalogueRecord(
                entry,
                record,
                UNVERIFIED,
                verification=OFF,
                approval=APPROVAL_NOT_REQUIRED,
                commit=entry.commit,
                key=entry.commit,
                cache_uri=entry.uri,
                root=root,
                location=location,
            )
        signers = self._signers(entry)
        approvers = self._approvers(entry) if require_approval else []
        fingerprint = _signers_fingerprint(signers)
        sources_fingerprint = _sources_fingerprint(sources)
        approvals_fingerprint = _approvals_fingerprint(
            require_approval, approvers, approval_sources
        )
        result = store.read_record(entry.uri, entry.commit, entry.version, scope)
        if (
            result is None
            or result.get("signers") != fingerprint
            or result.get("sources") != sources_fingerprint
            or result.get("approvals") != approvals_fingerprint
        ):
            result, keep = self._verify(entry, signers, sources)
            verified = result.pop("_verified", None)
            if require_approval:
                approval, approval_keep = self._approve(
                    entry, verified, approvers, approval_sources
                )
                result.update(approval)
                keep = keep and approval_keep
            else:
                result["approval"] = APPROVAL_NOT_REQUIRED
            result["signers"] = fingerprint
            result["sources"] = sources_fingerprint
            result["approvals"] = approvals_fingerprint
            if keep:
                store.write_record(
                    entry.uri, entry.commit, entry.version, result, scope
                )
        errors = tuple(result.get("errors") or ()) + tuple(
            result.get("approval_errors") or ()
        )
        if errors and self.settings.catalogue_policy != "warn":
            raise fail("; ".join(errors))
        if errors:
            logger.warning(
                "catalogue %s %s@%s fails verification, continuing under "
                "policy warn: %s",
                entry.key or entry.uri,
                entry.version,
                entry.commit,
                "; ".join(errors),
            )
        record_errors = bool(result.get("errors"))
        record: Optional[ReleaseRecord] = None
        if result.get("record"):
            try:
                record = ReleaseRecord.from_json(
                    str(result["record"]).encode("utf-8")
                )
            except (ReleaseError, AttributeError) as exc:
                raise fail(f"no usable release record: {exc}") from exc
        if record_errors:
            # Under warn with no verifiable record, the tree phase builds it.
            record = None
        return CatalogueRecord(
            entry,
            record,
            result.get("signer") or UNVERIFIED,
            errors=errors,
            verification=FAILED if record_errors else VERIFIED,
            record_source=result.get("record_source") or "",
            approval=result.get("approval") or APPROVAL_NOT_REQUIRED,
            approver=result.get("approver") or "",
            approval_source=result.get("approval_source") or "",
            commit=entry.commit,
            key=entry.commit,
            cache_uri=entry.uri,
            source=record.source if record is not None else "",
            check_tree=record is not None,
        )

    def _approve(
        self,
        entry: CatalogueEntry,
        verified: Optional[Tuple[bytes, bytes]],
        approvers: List[TrustedSigner],
        sources: List[ApprovalSource],
        first: Optional[Tuple[str, _ApprovalFetch]] = None,
    ) -> Tuple[dict, bool]:
        """Find a verifying approval of the release ``_verify`` passed.

        Args:
            entry: The pin.
            verified: The exact signed record bytes and the public key that
                verified them; None when the release did not verify.
            approvers: The approvers of the pin's uri.
            sources: The approval sources of the pin's uri, in order.
            first: A label and a fetch of approvals tried before ``sources``
                (the approval referrers of an OCI pin's digest).

        Returns:
            The approval fields of the result, and whether they may be cached:
            only an approval that verified is cached, so an approval
            published or fixed after a failure is found on the next try.
        """
        if verified is None:
            # The release errors are reported; under policy warn, lineage
            # also says why no approval was looked for.
            errors = []
            if self.settings.catalogue_policy == "warn":
                errors = ["approval: not checked because the release did not verify"]
            return {"approval": APPROVAL_MISSING, "approval_errors": errors}, False
        blob, signer_pem = verified
        record = ReleaseRecord.from_json(blob)
        failures: List[str] = []
        found = False
        # Only approvers scoped to the release's signed source may approve it.
        approvers = _signers_for_source(approvers, record.source)
        candidates: List[Tuple[str, _ApprovalFetch]] = []
        if approvers:
            candidates = [first] if first else []
            for source in sources:
                candidates.append(
                    (
                        _describe_source(source),
                        lambda source=source: self._fetch_approvals(source, record),
                    )
                )
        if not approvers:
            failures.append(f"no trusted approver for source {record.source}")
        elif not candidates:
            failures.append(
                f"no approval source is configured for {entry.identity_uri}"
            )
        for label, fetch in candidates:
            try:
                approvals, unreadable = fetch()
            except (FetchError, DistributionError) as exc:
                failures.append(f"{label}: {exc}")
                continue
            failures.extend(f"{label}: {error}" for error in unreadable)
            for approval_json, signature in approvals:
                found = True
                try:
                    approver = verify_approval(
                        approval_json, signature.strip(), blob, approvers, signer_pem
                    )
                except ApprovalError as exc:
                    failures.append(f"{label}: {exc}")
                    continue
                return (
                    {
                        "approval": APPROVED,
                        "approver": approver,
                        "approval_source": label,
                    },
                    True,
                )
        names = ", ".join(a.name for a in approvers) or "(none)"
        reason = (
            f"release {record.catalogue} {record.version} is not approved: this "
            f"server requires an approval signed by one of {names}; "
            + "; ".join(failures)
        )
        if self.settings.catalogue_policy == "warn":
            reason = f"approval: {reason}"
        return (
            {
                "approval": APPROVAL_FAILED if found else APPROVAL_MISSING,
                "approval_errors": [reason],
            },
            False,
        )

    def _fetch_approvals(
        self, source: ApprovalSource, record: ReleaseRecord
    ) -> Tuple[List[Tuple[bytes, str]], List[str]]:
        """Fetch the approvals of ``record`` from one approval source.

        Returns:
            The ``(approval json, signature)`` pairs found, and the errors of
            approvals that were listed but could not be read.

        Raises:
            NoRecord: If the source holds no approval of the release.
            FetchError: If a git source cannot be fetched.
            DistributionError: If an OCI source cannot be read.
        """
        if isinstance(source, GitApprovalSource):
            prefix = f"{source.path.strip('/')}/" if source.path.strip("/") else ""
            path = f"{prefix}{record.catalogue}/{record.version}"
            try:
                approval_json, signature = fetch_git_files(
                    source.uri, [f"{path}.json", f"{path}.sig"]
                )
            except NoRecord as exc:
                raise NoRecord(f"no approval {path}.json at the tip") from exc
            return [(approval_json, signature.decode("utf-8", errors="replace"))], []
        access = self._http_access(None, _source_host(source))
        digest = manifest_digest(
            source.registry, source.repository, record.version, access=access
        )
        return self._approval_referrers(
            source.registry, source.repository, digest, access
        )

    @staticmethod
    def _approval_referrers(
        registry: str, repository: str, digest: str, access: HttpAccess
    ) -> Tuple[List[Tuple[bytes, str]], List[str]]:
        """Pull the approval referrers of ``digest``.

        Raises:
            NoRecord: If ``digest`` has no approval referrer.
            DistributionError: If the referrers cannot be listed.
        """
        descriptors = list_referrers(
            registry, repository, digest, APPROVAL_MEDIA_TYPE, access=access
        )
        if not descriptors:
            raise NoRecord(f"no approval referrer of {digest}")
        approvals: List[Tuple[bytes, str]] = []
        errors: List[str] = []
        for descriptor in descriptors:
            try:
                approvals.append(
                    pull_referrer(
                        registry,
                        repository,
                        descriptor["digest"],
                        APPROVAL_MEDIA_TYPE,
                        access=access,
                    )
                )
            except DistributionError as exc:
                errors.append(f"referrer {descriptor['digest']}: {exc}")
        return approvals, errors

    def _verify(
        self,
        entry: CatalogueEntry,
        signers: List[TrustedSigner],
        sources: List[RecordSource],
    ) -> Tuple[dict, bool]:
        """Check the record, pin and signature; return what to keep.

        The tree is not read here: the tree phase verifies it against the
        record it gets back.

        Returns:
            The result to keep, and whether it may be cached: a pass is
            cached; a failure is not cached when a source had no record or
            could not be reached, because the next try may pass.
        """
        errors: List[str] = []
        no_record = False
        signer: Optional[str] = None
        record: Optional[ReleaseRecord] = None
        record_source = ""
        verified: Optional[Tuple[bytes, bytes]] = None
        if not signers:
            errors.append("no trusted signers are configured")
        elif not sources:
            errors.append(f"no record source is configured for {entry.uri}")
            no_record = True
        else:
            failures: List[str] = []
            for source in sources:
                source_errors, signer, record, missing, verified = self._try_source(
                    entry, source, signers
                )
                if not source_errors:
                    # The first source that passes is used; earlier failures
                    # of sources that were not used are not reported.
                    record_source = _describe_source(source)
                    break
                for error in source_errors:
                    failures.append(f"{_describe_source(source)}: {error}")
                no_record = no_record or missing
                signer = None
                record = None
                verified = None
            else:
                errors.extend(failures)
        return (
            {
                "errors": errors,
                "signer": signer if not errors else None,
                "record": record.to_canonical_json().decode("utf-8") if record else "",
                "record_source": record_source,
                # Popped before the result is stored: the exact signed bytes
                # and the key that verified them, for the approval check.
                "_verified": verified if not errors else None,
            },
            not errors or not no_record,
        )

    def _try_source(
        self,
        entry: CatalogueEntry,
        source: RecordSource,
        signers: List[TrustedSigner],
    ) -> Tuple[
        List[str],
        Optional[str],
        Optional[ReleaseRecord],
        bool,
        Optional[Tuple[bytes, bytes]],
    ]:
        """Fetch and verify the record from one source.

        Returns:
            The source's errors (empty when it passed), the signer that
            verified the record, the record, whether the source held no
            record for the version or could not be reached, and the exact
            record bytes with the public key that verified them (None when
            the signature did not verify).
        """
        try:
            blob, signature = self._fetch_record(entry, source)
        except NoRecord as exc:
            return [str(exc)], None, None, True, None
        except (FetchError, DistributionError) as exc:
            # Unreachable or not yet published: may pass on the next try.
            return [str(exc)], None, None, True, None
        errors, signer, record, verified = self._check_record(
            entry, blob, signature, signers
        )
        return errors, signer, record, False, verified

    @staticmethod
    def _check_record(
        entry: CatalogueEntry,
        blob: bytes,
        signature: str,
        signers: List[TrustedSigner],
    ) -> Tuple[
        List[str],
        Optional[str],
        Optional[ReleaseRecord],
        Optional[Tuple[bytes, bytes]],
    ]:
        """Check one release record against the pin.

        The signature (:func:`verify_release`) by the signers whose
        ``sources`` include the record's signed ``source``, and the record's
        version and commit against the pin's.  The record is parsed before
        its signature is checked, to read its source; nothing it says is
        trusted unless a signer scoped to that source verifies it.  A record
        without a source (schema v1) fails.  The record's identity (catalogue
        name and source) is checked against the entry via
        ``check_record_identity`` after successful verification.  The tree is
        checked in the tree phase.

        Returns:
            The errors (empty when the record passed), the signer that
            verified it, the record (None when unreadable), and the exact
            record bytes with the public key that verified them (None when
            the signature did not verify).

        Raises:
            CatalogueError: When the record is a release of another
                catalogue than the one the entry pins, whatever the entry's
                local key: not a verification failure, but a mispinned space.
        """
        errors: List[str] = []
        signer: Optional[str] = None
        verified: Optional[Tuple[bytes, bytes]] = None
        try:
            record = ReleaseRecord.from_json(blob)
        except ReleaseError as exc:
            errors.append(f"unreadable release record: {exc}")
            return errors, None, None, None
        scoped = _signers_for_source(signers, record.source) if record.source else []
        if not record.source:
            errors.append(_no_source_error())
        elif not scoped:
            errors.append(f"no trusted signer for source {record.source}")
        else:
            try:
                signer = verify_release(blob, signature.strip(), scoped)
                verified = (blob, _verifying_key(blob, signature.strip(), scoped))
            except (SignatureError, ReleaseError) as exc:
                errors.append(str(exc))
        # Checked after the signature is verified: a record that verifies but
        # names another catalogue or source is a mispinned space, refused under
        # every policy, not a verification failure to serve under warn.
        if signer is not None:
            check_record_identity(entry, record)
        if record.version != entry.version:
            errors.append(
                f"release record is for version {record.version}, not {entry.version}"
            )
        if record.commit != entry.commit:
            errors.append(
                f"release record names commit {record.commit}, not {entry.commit}"
            )
        return errors, signer, record, verified

    def _fetch_record(
        self, entry: CatalogueEntry, source: RecordSource
    ) -> Tuple[bytes, str]:
        """Fetch ``(record json, signature)`` for the pin from one source."""
        if isinstance(source, GitRecordSource):
            # The public credential rule: a catalogue's ``credential`` never
            # applies to its record sources.
            return fetch_git_record(source.uri, source.path, entry.version)
        access = self._http_access(None, _source_host(source))
        work = Path(tempfile.mkdtemp(prefix="gb-record-"))
        try:
            if isinstance(source, OciRecordSource):
                bundle: ReleaseBundle = pull_oci(
                    source.registry,
                    source.repository,
                    entry.version,
                    work,
                    access=access,
                )
            else:
                wheel = fetch_wheel(
                    source.index, source.package, entry.version, work, access=access
                )
                bundle = unpack_wheel(wheel, work / "unpacked")
            return bundle.record_json, bundle.signature
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # -- PyPI and OCI pins ---------------------------------------------------

    def _http_access(self, entry: Optional[CatalogueEntry], host: str) -> HttpAccess:
        """The credentials and host limits of HTTP requests to ``host``.

        Every host a request reaches (redirects, wheel links, token realms)
        must be in ``catalogue_allowed_hosts``.  A private pin (``entry``
        with a ``credential``) uses only its space secret.  Anything else
        (a public pin, record and approval sources) uses the server's
        ``GBSERVER_CATALOGUE_CREDENTIAL_<HOST_SLUG>``, else no credential.  A
        value ``user:password`` is sent as basic auth, any other value as a
        bearer token.

        Raises:
            CatalogueError: If a private pin's secret is missing.
        """
        allowed = frozenset(h.lower() for h in self.settings.catalogue_allowed_hosts)
        value = ""
        realm_hosts = None
        if entry is not None and entry.is_private:
            token = self._credential(entry)
            value = token.token if token else ""
            # The space's secret never leaves the pin's own service.
            realm_hosts = frozenset({host.lower()})
        else:
            slug = host_slug(host)
            if slug:
                value = os.environ.get(ENV_VAR_CATALOGUE_CREDENTIAL_PREFIX + slug, "")
        if not value:
            return HttpAccess(allowed_hosts=allowed)
        username, sep, password = value.partition(":")
        if sep and username:
            return HttpAccess(
                username=username,
                password=password,
                allowed_hosts=allowed,
                realm_hosts=realm_hosts,
            )
        return HttpAccess(bearer=value, allowed_hosts=allowed, realm_hosts=realm_hosts)

    def _record_bundle(self, entry: CatalogueEntry) -> CatalogueRecord:
        """Read a ``pypi+https``/``pypi+http`` or ``oci`` pin's record.

        Hosts are checked before any network access.  The bundle (a wheel
        or an OCI artifact) is fetched by its pinned digest into a scratch
        directory, verified there, and only then installed into the store
        under ``sha256-<hex>`` of the pin's identity uri.  The tree alone is
        checked later, by the tree phase; a later resolution reads the store
        and, while the verification result holds, makes no HTTP request.
        """

        def fail(reason: str) -> CatalogueError:
            return CatalogueError(entry.key or entry.uri, reason, entry.version, entry.commit)

        pin = check_bundle_pin(entry)
        allowed = {h.lower() for h in self.settings.catalogue_allowed_hosts}
        if pin.host not in allowed:
            raise fail(f"host {pin.host!r} is not in catalogue_allowed_hosts")
        policy = self.settings.catalogue_policy
        sources = [] if policy == "off" else self._record_sources(entry)
        require_approval = policy != "off" and self.settings.catalogue_require_approval
        approval_sources = self._approval_sources(entry) if require_approval else []
        for kind, configured in (
            ("record", sources),
            ("approval", approval_sources),
        ):
            for source in configured:
                source_host = _source_host(source)
                if source_host not in allowed:
                    raise fail(
                        f"{kind} source host {source_host or '(none)'!r} is not in "
                        "catalogue_allowed_hosts"
                    )
        scope = self._scope(entry)
        access = self._http_access(entry, pin.host)
        store = self.store()
        uri = entry.identity_uri
        key = bundle_key(entry.pin_digest)
        stored = store.read_bundle(uri, key, scope)
        work: Optional[Path] = None
        try:
            if stored is None:
                work = Path(tempfile.mkdtemp(prefix="gb-bundle-"))
                bundle, bundle_source = self._fetch_bundle(entry, pin, access, work)
                root = bundle.tree
                record_json, signature = bundle.record_json, bundle.signature
            else:
                root = store.tree_dir(uri, key, scope)
                record_json = stored["record_json"]
                signature = stored["signature"]
                bundle_source = stored["record_source"]

            def install() -> Path:
                if stored is not None:
                    return root
                store.write_bundle(
                    uri, key, record_json, signature, bundle_source, scope
                )
                return store.install_tree(uri, key, root, scope)

            if policy == "off":
                record = self._bundle_record_off(entry, pin, root, record_json)
                return CatalogueRecord(
                    entry,
                    record,
                    UNVERIFIED,
                    verification=OFF,
                    approval=APPROVAL_NOT_REQUIRED,
                    commit=entry.commit,
                    key=key,
                    cache_uri=uri,
                    root=install(),
                    check_tree=True,
                    location=entry.uri,
                )
            signers = self._signers(entry)
            approvers = self._approvers(entry) if require_approval else []
            fingerprint = _signers_fingerprint(signers)
            sources_fingerprint = _sources_fingerprint(sources)
            approvals_fingerprint = _approvals_fingerprint(
                require_approval, approvers, approval_sources
            )
            # The result is re-checked against the pin on every hit: the
            # digest alone does not pin the version and commit.
            result = (
                store.read_record(uri, key, entry.version, scope)
                if stored is not None
                else None
            )
            if result is not None and not _result_matches(result, entry):
                result = None
            keep = False
            if (
                result is None
                or result.get("signers") != fingerprint
                or result.get("sources") != sources_fingerprint
                or result.get("approvals") != approvals_fingerprint
            ):
                result, keep = self._verify_bundle(
                    entry,
                    pin,
                    access,
                    (record_json, signature, bundle_source),
                    signers,
                    sources,
                )
                verified = result.pop("_verified", None)
                if require_approval:
                    first = None
                    if pin.channel == "oci":
                        first = (
                            f"referrers of {entry.uri}",
                            lambda: self._approval_referrers(
                                pin.base_url, pin.name, pin.digest, access
                            ),
                        )
                    approval, approval_keep = self._approve(
                        entry, verified, approvers, approval_sources, first
                    )
                    result.update(approval)
                    keep = keep and approval_keep
                else:
                    result["approval"] = APPROVAL_NOT_REQUIRED
                result["signers"] = fingerprint
                result["sources"] = sources_fingerprint
                result["approvals"] = approvals_fingerprint
            errors = tuple(result.get("errors") or ()) + tuple(
                result.get("approval_errors") or ()
            )
            if errors and policy != "warn":
                # Under fail an unverified bundle is not installed.
                raise fail("; ".join(errors))
            if errors:
                logger.warning(
                    "catalogue %s %s (%s) fails verification, continuing under "
                    "policy warn: %s",
                    entry.key or entry.uri,
                    entry.version,
                    entry.uri,
                    "; ".join(errors),
                )
            record_errors = bool(result.get("errors"))
            record: Optional[ReleaseRecord] = None
            if result.get("record"):
                try:
                    record = ReleaseRecord.from_json(
                        str(result["record"]).encode("utf-8")
                    )
                except (ReleaseError, AttributeError) as exc:
                    raise fail(f"no usable release record: {exc}") from exc
            if record_errors:
                # Under warn with no verifiable record, the tree phase builds it.
                record = None
            root = install()
            if keep:
                store.write_record(uri, key, entry.version, result, scope)
            return CatalogueRecord(
                entry,
                record,
                result.get("signer") or UNVERIFIED,
                errors=errors,
                verification=FAILED if record_errors else VERIFIED,
                record_source=result.get("record_source") or "",
                approval=result.get("approval") or APPROVAL_NOT_REQUIRED,
                approver=result.get("approver") or "",
                approval_source=result.get("approval_source") or "",
                commit=entry.commit,
                key=key,
                cache_uri=uri,
                source=record.source if record is not None else "",
                root=root,
                check_tree=record is not None,
                location=entry.uri,
            )
        finally:
            if work is not None:
                shutil.rmtree(work, ignore_errors=True)

    @staticmethod
    def _fetch_bundle(
        entry: CatalogueEntry, pin: BundlePin, access: HttpAccess, work: Path
    ) -> Tuple[ReleaseBundle, str]:
        """Fetch the pinned wheel or OCI artifact into ``work`` and unpack it.

        Returns:
            The bundle, and a description of the record it carries.

        Raises:
            CatalogueError: If it cannot be fetched or unpacked, or does not
                match the pinned digest.
        """
        try:
            if pin.channel == "pypi":
                wheel = fetch_wheel(
                    pin.base_url,
                    pin.name,
                    pin.version,
                    work / "download",
                    expected_sha256=entry.digest,
                    access=access,
                )
                return unpack_wheel(wheel, work / "unpacked"), f"wheel {entry.uri}"
            bundle = pull_oci(pin.base_url, pin.name, pin.digest, work, access=access)
            return bundle, f"artifact {entry.uri}"
        except DistributionError as exc:
            raise CatalogueError(
                entry.key or entry.uri, f"cannot fetch: {exc}", entry.version, entry.commit
            ) from exc

    @staticmethod
    def _package_error(pin: BundlePin, record: ReleaseRecord) -> Optional[str]:
        """Why a PyPI pin's package cannot hold ``record`` (None if it can)."""
        if pin.channel != "pypi":
            return None
        expected = f"gb-catalogue-{record.catalogue}"
        if _normalise_package(pin.name) != _normalise_package(expected):
            return f"package {pin.name} does not hold catalogue {record.catalogue}"
        return None

    def _bundle_record_off(
        self,
        entry: CatalogueEntry,
        pin: BundlePin,
        root: Path,
        record_json: bytes,
    ) -> ReleaseRecord:
        """The record of a bundle under policy ``off``: no signature check.

        The record the bundle carries, or one built from the tree when it
        carries none.  The tree is checked against it later, by the tree
        phase.

        Raises:
            CatalogueError: If the version, commit or package do not match
                the record.
        """
        errors: List[str] = []
        try:
            if record_json:
                record = ReleaseRecord.from_json(record_json)
            else:
                record = build_release_record(root, entry.commit)
        except ReleaseError as exc:
            raise CatalogueError(
                entry.key or entry.uri,
                f"no usable release record: {exc}",
                entry.version,
                entry.commit,
            ) from exc
        check_record_identity(entry, record)
        if record.version != entry.version:
            errors.append(
                f"release record is for version {record.version}, not {entry.version}"
            )
        if record.commit != entry.commit:
            errors.append(
                f"release record names commit {record.commit}, not {entry.commit}"
            )
        package_error = self._package_error(pin, record)
        if package_error:
            errors.append(package_error)
        if errors:
            raise CatalogueError(
                entry.key or entry.uri, "; ".join(errors), entry.version, entry.commit
            )
        return record

    def _verify_bundle(
        self,
        entry: CatalogueEntry,
        pin: BundlePin,
        access: HttpAccess,
        carried: Tuple[bytes, str, str],
        signers: List[TrustedSigner],
        sources: List[RecordSource],
    ) -> Tuple[dict, bool]:
        """Find a record that verifies the bundle; return what to keep.

        Candidates, in order: the record the bundle carries, the release
        referrers of an OCI pin's digest, then the configured record
        sources.  Each is checked with :meth:`_check_record` and, for a PyPI
        pin, against the package name; the first that passes is used.  The
        tree is checked later, by the tree phase.

        Args:
            entry: The pin.
            pin: Where it is fetched from.
            access: The pin's HTTP access (for its referrers).
            carried: The record bytes, signature and description of the
                record the bundle carries (``b""`` when none).
            signers: The trusted signers of the pin's identity uri.
            sources: The record sources of the pin's identity uri.

        Returns:
            The result, as :meth:`_verify` returns it, and whether it may be
            cached.
        """
        errors: List[str] = []
        failures: List[str] = []
        no_record = False
        chosen: Optional[Tuple[str, str, ReleaseRecord, Tuple[bytes, bytes]]] = None
        record_json, signature, carried_label = carried

        def attempt(label: str, fetch: _RecordFetch) -> bool:
            nonlocal chosen, no_record
            try:
                blob, sig = fetch()
            except (FetchError, DistributionError) as exc:
                # Unreachable or not yet published: may pass on the next try.
                failures.append(f"{label}: {exc}")
                no_record = True
                return False
            found, signer, record, verified = self._check_record(
                entry, blob, sig, signers
            )
            package_error = self._package_error(pin, record) if record else None
            if package_error:
                found.append(package_error)
            if found or signer is None or record is None or verified is None:
                failures.extend(f"{label}: {error}" for error in found)
                return False
            chosen = (signer, label, record, verified)
            return True

        if not signers:
            errors.append("no trusted signers are configured")
        else:
            candidates: List[Tuple[str, _RecordFetch]] = []
            if record_json:
                candidates.append((carried_label, lambda: (record_json, signature)))
            done = any(attempt(label, fetch) for label, fetch in candidates)
            if not done and pin.channel == "oci":
                done = self._attempt_release_referrers(entry, pin, access, attempt)
            if not done:
                for source in sources:
                    if attempt(
                        _describe_source(source),
                        lambda source=source: self._fetch_record(entry, source),
                    ):
                        done = True
                        break
            if not done:
                if not failures:
                    no_record = True
                    errors.append(
                        f"no release record: {carried_label} carries none, and "
                        f"no record source is configured for {entry.identity_uri}"
                    )
                errors.extend(failures)
        record: Optional[ReleaseRecord] = chosen[2] if chosen else None
        return (
            {
                "errors": errors,
                "signer": chosen[0] if chosen and not errors else None,
                "record": record.to_canonical_json().decode("utf-8") if record else "",
                "record_source": chosen[1] if chosen else "",
                "_verified": chosen[3] if chosen and not errors else None,
            },
            not errors or not no_record,
        )

    def _attempt_release_referrers(
        self,
        entry: CatalogueEntry,
        pin: BundlePin,
        access: HttpAccess,
        attempt: Callable[[str, _RecordFetch], bool],
    ) -> bool:
        """Try the release referrers of an OCI pin's digest, in order."""
        try:
            descriptors = list_referrers(
                pin.base_url, pin.name, pin.digest, RECORD_MEDIA_TYPE, access=access
            )
        except DistributionError as exc:
            listing_error = exc

            def listing_failed() -> Tuple[bytes, str]:
                raise listing_error

            return attempt(f"referrers of {entry.uri}", listing_failed)
        for descriptor in descriptors:
            digest = descriptor["digest"]
            if attempt(
                f"referrer {digest} of {entry.uri}",
                lambda digest=digest: pull_referrer(
                    pin.base_url, pin.name, digest, RECORD_MEDIA_TYPE, access=access
                ),
            ):
                return True
        return False


def _result_matches(result: dict, entry: CatalogueEntry) -> bool:
    """Whether a cached result's record names the pin's version and commit."""
    try:
        record = ReleaseRecord.from_json(str(result["record"]).encode("utf-8"))
    except (KeyError, ReleaseError):
        return False
    return record.version == entry.version and record.commit == entry.commit


def _normalise_package(name: str) -> str:
    """The PEP 503 normalised form of a distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()
