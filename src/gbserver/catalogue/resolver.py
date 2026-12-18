#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Open a pinned catalogue: fetch it, verify it, and say what steps it has."""

import hashlib
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Mapping, Optional, Tuple
from urllib.parse import urlparse

from gbcommon.catalogue.contenthash import ContentHashError, step_content_hash
from gbcommon.catalogue.distribution import (
    DistributionError,
    ReleaseBundle,
    fetch_wheel,
    pull_oci,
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
from gbcommon.catalogue.signing import SignatureError, TrustedSigner, verify_release
from gbserver.catalogue.config import CatalogueEntry
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.settings import catalogue_settings
from gbserver.catalogue.store import (
    SHARED_SCOPE,
    CatalogueStore,
    FetchError,
    NoRecord,
    catalogue_host,
    fetch_git_record,
    space_scope,
)
from gbserver.types.deployment import (
    GBServerDeploymentSettings,
    GitRecordSource,
    OciRecordSource,
    PypiRecordSource,
    RecordSource,
)
from gbserver.utils.git_auth import GitToken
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

_GIT_SCHEMES = ("git+https", "git+ssh", "git+file")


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
    """

    entry: CatalogueEntry
    root: Path
    record: Optional[ReleaseRecord]
    signer: str
    errors: Tuple[str, ...] = field(default=())
    verification: str = field(default="")
    record_source: str = field(default="")
    commit: str = field(default="")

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
                        self.entry.name, f"cannot hash step {name}@{major}: {exc}"
                    ) from exc
                return StepRecord(name, major, step_dir, digest, tuple(images))
        raise CatalogueError(self.entry.name, f"step {name}@{major} vanished")


def _signers_fingerprint(signers: List[TrustedSigner]) -> str:
    digest = hashlib.sha256()
    for signer in signers:
        digest.update(signer.name.encode() + b"\0" + signer.public_key_pem + b"\0")
    return digest.hexdigest()


def _sources_fingerprint(sources: List[RecordSource]) -> str:
    """The fingerprint of a configured source list (a change re-verifies)."""
    canonical = json.dumps(
        [source.model_dump() for source in sources], sort_keys=True
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _describe_source(source: RecordSource) -> str:
    """A short, stable description of a record source, for errors and lineage."""
    if isinstance(source, OciRecordSource):
        return f"oci {source.registry}/{source.repository}"
    if isinstance(source, PypiRecordSource):
        return f"pypi {source.package} at {source.index}"
    if source.path:
        return f"git {source.uri}/{source.path}"
    return f"git {source.uri}"


def _source_host(source: RecordSource) -> str:
    """The host a record source is reached on (``git+file`` is localhost)."""
    if isinstance(source, OciRecordSource):
        return (urlparse(source.registry).hostname or "").lower()
    if isinstance(source, PypiRecordSource):
        return (urlparse(source.index).hostname or "").lower()
    return catalogue_host(source.uri)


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

    def store(self) -> CatalogueStore:
        """The catalogue store of the settings."""
        configured = self.settings.catalogue_store_dir
        if configured:
            return CatalogueStore(Path(configured))
        data_dir = os.environ.get("GBSERVER_DATA_DIR") or str(Path.home() / ".gbserver")
        return CatalogueStore(Path(data_dir) / "catalogues")

    def _signers(self, entry: CatalogueEntry) -> List[TrustedSigner]:
        signers = []
        for cfg in self.settings.catalogue_trusted_signers:
            # A signer may be limited to catalogue uris; match on the uri,
            # never on the space's local name for the catalogue.
            if cfg.catalogues and entry.uri not in cfg.catalogues:
                continue
            try:
                pem = Path(cfg.public_key_file).read_bytes()
            except OSError as exc:
                raise CatalogueError(
                    entry.name,
                    f"cannot read the public key of signer {cfg.name!r}: {exc}",
                    entry.version,
                    entry.commit,
                ) from exc
            signers.append(TrustedSigner(name=cfg.name, public_key_pem=pem))
        return signers

    def _record_sources(self, entry: CatalogueEntry) -> List[RecordSource]:
        """The configured record sources of the pin's uri, in order."""
        for config in self.settings.catalogue_record_sources:
            if config.uri == entry.uri:
                return list(config.sources)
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
                    entry.name,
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
                entry.name,
                f"the space has no secret {entry.credential!r} for the "
                "catalogue's 'credential'",
                entry.version,
                entry.commit,
            )
        return GitToken(label=f"secret:{entry.credential}", token=value)

    def open(self, entry: CatalogueEntry) -> OpenCatalogue:
        """Open a pinned catalogue.

        Args:
            entry: The pin.

        Returns:
            The catalogue, ready to serve.

        Raises:
            CatalogueError: If it is refused, cannot be fetched, or does not
                verify under policy ``fail``.
        """
        scheme = entry.uri.split(":", 1)[0]
        if entry.is_file:
            return self._open_file(entry)
        if scheme not in _GIT_SCHEMES:
            raise CatalogueError(
                entry.name,
                f"unsupported catalogue uri {entry.uri!r}",
                entry.version,
                entry.commit,
            )
        if entry.is_development_pin:
            return self._open_development_pin(entry)
        return self._open_git(entry)

    def _open_development_pin(self, entry: CatalogueEntry) -> OpenCatalogue:
        """Open a branch pin, or a commit pinned without a version.

        The host allowlist, the credential and the store scope apply as for a
        release pin.  A branch is resolved to its head commit; that commit is
        fetched into the store like a pinned one.  No record source is read
        and no signature is checked: the tree itself is the record, and
        lineage names the signer ``unreleased``.
        """

        def fail(reason: str, commit: str = "") -> CatalogueError:
            what = f"branch {entry.branch!r}: " if entry.branch else ""
            return CatalogueError(entry.name, what + reason, "", commit or entry.commit)

        if not self.settings.development_server:
            raise fail(
                "branch and unreleased commit pins are accepted only by a "
                "development server"
            )
        host = catalogue_host(entry.uri)
        allowed = {h.lower() for h in self.settings.catalogue_allowed_hosts}
        if host not in allowed:
            raise fail(f"host {host or '(none)'!r} is not in catalogue_allowed_hosts")
        store = self.store()
        scope = self._scope(entry)
        credential = self._credential(entry)
        commit = entry.commit
        if entry.branch:
            try:
                commit = store.resolve_branch(entry.uri, entry.branch, credential)
            except FetchError as exc:
                raise fail(f"cannot resolve the branch head: {exc}") from exc
        try:
            store.fetch(entry.uri, commit, scope, credential)
        except FetchError as exc:
            raise fail(f"cannot fetch: {exc}", commit) from exc
        root = store.tree_dir(entry.uri, commit, scope)
        try:
            record = build_release_record(root, commit)
        except ReleaseError as exc:
            raise fail(f"cannot read the catalogue tree: {exc}", commit) from exc
        return OpenCatalogue(entry, root, record, UNRELEASED, commit=commit)

    def _open_file(self, entry: CatalogueEntry) -> OpenCatalogue:
        if not self.settings.development_server:
            raise CatalogueError(
                entry.name,
                "file:// catalogues are accepted only by a development server",
                entry.version,
                entry.commit,
            )
        from urllib.parse import unquote, urlparse

        root = Path(unquote(urlparse(entry.uri).path))
        if not root.is_absolute() or not (root / "catalogue.yaml").is_file():
            raise CatalogueError(
                entry.name, f"no catalogue.yaml at {root}", entry.version, entry.commit
            )
        return OpenCatalogue(entry, root, None, UNRELEASED)

    def _open_git(self, entry: CatalogueEntry) -> OpenCatalogue:
        def fail(reason: str) -> CatalogueError:
            return CatalogueError(entry.name, reason, entry.version, entry.commit)

        host = catalogue_host(entry.uri)
        allowed = {h.lower() for h in self.settings.catalogue_allowed_hosts}
        if host not in allowed:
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
        store = self.store()
        scope = self._scope(entry)
        credential = self._credential(entry)
        try:
            store.fetch(entry.uri, entry.commit, scope, credential)
        except FetchError as exc:
            raise fail(f"cannot fetch: {exc}") from exc
        root = store.tree_dir(entry.uri, entry.commit, scope)
        if policy == "off":
            # Nothing is fetched or verified: the tree is the record.
            try:
                record = build_release_record(root, entry.commit)
            except ReleaseError as exc:
                raise fail(f"cannot read the catalogue tree: {exc}") from exc
            return OpenCatalogue(entry, root, record, UNVERIFIED, (), verification=OFF)
        signers = self._signers(entry)
        fingerprint = _signers_fingerprint(signers)
        sources_fingerprint = _sources_fingerprint(sources)
        result = store.read_result(entry.uri, entry.commit, entry.version, scope)
        if (
            result is None
            or result.get("signers") != fingerprint
            or result.get("sources") != sources_fingerprint
        ):
            result, keep = self._verify(entry, root, signers, sources)
            result["signers"] = fingerprint
            result["sources"] = sources_fingerprint
            if keep:
                store.write_result(
                    entry.uri, entry.commit, entry.version, result, scope
                )
        errors = tuple(result.get("errors") or ())
        if errors and self.settings.catalogue_policy != "warn":
            raise fail("; ".join(errors))
        if errors:
            logger.warning(
                "catalogue %s %s@%s fails verification, continuing under "
                "policy warn: %s",
                entry.name,
                entry.version,
                entry.commit,
                "; ".join(errors),
            )
        try:
            record = ReleaseRecord.from_json(result["record"].encode("utf-8"))
        except (KeyError, ReleaseError, AttributeError) as exc:
            raise fail(f"no usable release record: {exc}") from exc
        return OpenCatalogue(
            entry,
            root,
            record,
            result.get("signer") or UNVERIFIED,
            errors,
            verification=FAILED if errors else VERIFIED,
            record_source=result.get("record_source") or "",
        )

    def _verify(
        self,
        entry: CatalogueEntry,
        root: Path,
        signers: List[TrustedSigner],
        sources: List[RecordSource],
    ) -> Tuple[dict, bool]:
        """Check record, pin, tree and signature; return what to keep.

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
        if not signers:
            errors.append("no trusted signers are configured")
        elif not sources:
            errors.append(f"no record source is configured for {entry.uri}")
            no_record = True
        else:
            failures: List[str] = []
            for source in sources:
                source_errors, signer, record, missing = self._try_source(
                    entry, root, source, signers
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
            else:
                errors.extend(failures)
        if record is None:
            # Only reachable under policy warn: serve what the tree itself says.
            try:
                record = build_release_record(root, entry.commit)
            except ReleaseError as exc:
                errors.append(f"cannot read the catalogue tree: {exc}")
        return (
            {
                "errors": errors,
                "signer": signer if not errors else None,
                "record": record.to_canonical_json().decode("utf-8") if record else "",
                "record_source": record_source,
            },
            not errors or not no_record,
        )

    def _try_source(
        self,
        entry: CatalogueEntry,
        root: Path,
        source: RecordSource,
        signers: List[TrustedSigner],
    ) -> Tuple[List[str], Optional[str], Optional[ReleaseRecord], bool]:
        """Fetch and verify the record from one source.

        Returns:
            The source's errors (empty when it passed), the signer that
            verified the record, the record, and whether the source held no
            record for the version or could not be reached.
        """
        try:
            blob, signature = self._fetch_record(entry, source)
        except NoRecord as exc:
            return [str(exc)], None, None, True
        except (FetchError, DistributionError) as exc:
            # Unreachable or not yet published: may pass on the next try.
            return [str(exc)], None, None, True
        errors: List[str] = []
        signer: Optional[str] = None
        try:
            signer = verify_release(blob, signature.strip(), signers)
        except (SignatureError, ReleaseError) as exc:
            errors.append(str(exc))
        try:
            record = ReleaseRecord.from_json(blob)
        except ReleaseError as exc:
            errors.append(f"unreadable release record: {exc}")
            return errors, signer, None, False
        if record.version != entry.version:
            errors.append(
                f"release record is for version {record.version}, not {entry.version}"
            )
        if record.commit != entry.commit:
            errors.append(
                f"release record names commit {record.commit}, not {entry.commit}"
            )
        try:
            verify_tree(root, record)
        except ReleaseError as exc:
            errors.append(str(exc))
        return errors, signer, record, False

    def _fetch_record(
        self, entry: CatalogueEntry, source: RecordSource
    ) -> Tuple[bytes, str]:
        """Fetch ``(record json, signature)`` for the pin from one source."""
        if isinstance(source, GitRecordSource):
            # The public credential rule: a catalogue's ``credential`` never
            # applies to its record sources.
            return fetch_git_record(source.uri, source.path, entry.version)
        work = Path(tempfile.mkdtemp(prefix="gb-record-"))
        try:
            if isinstance(source, OciRecordSource):
                bundle: ReleaseBundle = pull_oci(
                    source.registry, source.repository, entry.version, work
                )
            else:
                wheel = fetch_wheel(source.index, source.package, entry.version, work)
                bundle = unpack_wheel(wheel, work / "unpacked")
            return bundle.record_json, bundle.signature
        finally:
            shutil.rmtree(work, ignore_errors=True)
