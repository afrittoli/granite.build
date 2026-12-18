#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Open a pinned catalogue: fetch it, verify it, and say what steps it has."""

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Mapping, Optional, Tuple

from gbcommon.catalogue.contenthash import ContentHashError, step_content_hash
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
    CatalogueStore,
    FetchError,
    catalogue_host,
)
from gbserver.types.deployment import GBServerDeploymentSettings
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: Lineage's value for a signer of a catalogue that was not released.
UNRELEASED = "unreleased"
#: Lineage's value for a signer under ``warn`` when verification failed.
UNVERIFIED = "unverified"

_GIT_SCHEMES = ("git+https", "git+ssh", "git+file")


@dataclass(frozen=True)
class OpenCatalogue:
    """A catalogue ready to serve steps.

    Attributes:
        entry: The pin it was opened from.
        root: The directory holding the catalogue tree.
        record: The release record (None for a live ``file://`` catalogue).
        signer: The signer that verified the record; ``unreleased`` for a live
            catalogue, ``unverified`` when verification failed under ``warn``.
        errors: Verification failures (non-empty only under ``warn``).
    """

    entry: CatalogueEntry
    root: Path
    record: Optional[ReleaseRecord]
    signer: str
    errors: Tuple[str, ...] = field(default=())

    @property
    def unreleased(self) -> bool:
        """Whether this is a live, unsigned ``file://`` catalogue."""
        return self.record is None

    def majors(self, name: str) -> List[int]:
        """The majors of step ``name`` this catalogue has, ascending."""
        if self.record is not None:
            return sorted(s.major for s in self.record.steps if s.name == name)
        return sorted(
            d.major for _, d in discover_steps(self.root) if d.name == name
        )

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


class CatalogueResolver:
    """Fetch, verify and open the catalogues a space pins."""

    def __init__(
        self,
        settings: Optional[GBServerDeploymentSettings] = None,
        secrets: Optional[Mapping[str, str]] = None,
    ) -> None:
        """Create a resolver.

        Args:
            settings: The server settings; the server's own when None.
            secrets: The space's secrets for git credentials.  Must not hold a
                user's secrets.
        """
        self._settings = settings
        self._secrets = secrets or {}

    @property
    def settings(self) -> GBServerDeploymentSettings:
        """The settings in force."""
        return self._settings or catalogue_settings()

    def store(self) -> CatalogueStore:
        """The catalogue store of the settings."""
        configured = self.settings.catalogue_store_dir
        if configured:
            return CatalogueStore(Path(configured))
        data_dir = os.environ.get("GBSERVER_DATA_DIR") or str(
            Path.home() / ".gbserver"
        )
        return CatalogueStore(Path(data_dir) / "catalogues")

    def _signers(self, entry: CatalogueEntry) -> List[TrustedSigner]:
        signers = []
        for cfg in self.settings.catalogue_trusted_signers:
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
        return self._open_git(entry)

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
        store = self.store()
        try:
            store.fetch(entry.uri, entry.commit, entry.version, self._secrets)
        except FetchError as exc:
            raise fail(f"cannot fetch: {exc}") from exc
        root = store.tree_dir(entry.uri, entry.commit)
        signers = self._signers(entry)
        fingerprint = _signers_fingerprint(signers)
        result = store.read_result(entry.uri, entry.commit, entry.version)
        if result is None or result.get("signers") != fingerprint:
            result = self._verify(entry, root, store, signers)
            result["signers"] = fingerprint
            store.write_result(entry.uri, entry.commit, entry.version, result)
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
            entry, root, record, result.get("signer") or UNVERIFIED, errors
        )

    @staticmethod
    def _verify(
        entry: CatalogueEntry,
        root: Path,
        store: CatalogueStore,
        signers: List[TrustedSigner],
    ) -> dict:
        """Check record, pin, tree and signature; return what to keep."""
        errors: List[str] = []
        signer: Optional[str] = None
        record: Optional[ReleaseRecord] = None
        stored = store.read_record(entry.uri, entry.commit, entry.version)
        if stored is None:
            errors.append(f"no release record releases/{entry.version}.json")
        else:
            blob, signature = stored
            if not signers:
                errors.append("no trusted signers are configured")
            else:
                try:
                    signer = verify_release(blob, signature.strip(), signers)
                except (SignatureError, ReleaseError) as exc:
                    errors.append(str(exc))
            try:
                record = ReleaseRecord.from_json(blob)
            except ReleaseError as exc:
                errors.append(f"unreadable release record: {exc}")
        if record is not None:
            if record.version != entry.version:
                errors.append(
                    f"release record is for version {record.version}, "
                    f"not {entry.version}"
                )
            if record.commit != entry.commit:
                errors.append(
                    f"release record names commit {record.commit}, not {entry.commit}"
                )
            try:
                verify_tree(root, record)
            except ReleaseError as exc:
                errors.append(str(exc))
        else:
            # Only reachable under policy warn: serve what the tree itself says.
            try:
                record = build_release_record(root, entry.commit)
            except ReleaseError as exc:
                errors.append(f"cannot read the catalogue tree: {exc}")
        return {
            "errors": errors,
            "signer": signer if not errors else None,
            "record": record.to_canonical_json().decode("utf-8") if record else "",
        }
