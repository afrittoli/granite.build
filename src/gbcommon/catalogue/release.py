#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Release records for step catalogues.

A release is a git commit plus a record of every step's content hash.  CI
builds the record from the catalogue tree and signs its canonical JSON form;
the server later checks that the record names the pinned version and commit,
that the tree still has the recorded content, and that the signature verifies
under its policy.

The canonical JSON is deterministic: keys are sorted, separators are compact,
and steps are ordered by ``(name, major)``.  Two records with the same content
therefore produce the same bytes, which is what makes a signature over those
bytes meaningful.

Schema ``gb-release-record/v2`` adds ``source``, the canonical git URI the
release was cut from (see :mod:`gbcommon.catalogue.source`), so the signature
covers it.  A ``v1`` record has no source; it parses with ``source=""`` and
encodes back to its own ``v1`` bytes.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet

from gbcommon.catalogue.contenthash import (
    DEFAULT_EXCLUDES,
    ContentHashError,
    step_content_hash,
)
from gbcommon.catalogue.definition import (
    DefinitionError,
    StepDefinition,
    load_definition,
)
from gbcommon.catalogue.source import canonical_source

RELEASE_RECORD_SCHEMA = "gb-release-record/v2"
#: The schema of records cut before releases named their source.
RELEASE_RECORD_SCHEMA_V1 = "gb-release-record/v1"

_CATALOGUE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_CONTENT_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}")
_IMAGE_REFERENCE_RE = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_STEP_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")

_CATALOGUE_KEYS = frozenset({"name", "version", "requires", "images"})
_RECORD_KEYS = frozenset(
    {"schema", "catalogue", "version", "commit", "source", "steps"}
)
_RECORD_KEYS_V1 = _RECORD_KEYS - {"source"}
_STEP_KEYS = frozenset({"name", "major", "dir", "content_hash", "images"})

_DISCOVERY_EXCLUDES: tuple[str, ...] = (*DEFAULT_EXCLUDES, ".git")


class ReleaseError(ValueError):
    """Raised when a catalogue release record cannot be built or verified."""


@dataclass(frozen=True)
class CatalogueManifest:
    """The ``catalogue.yaml`` at a catalogue's root.

    Attributes:
        name: The catalogue name, e.g. ``acme-eval``.
        version: The catalogue version, ``MAJOR.MINOR.PATCH``.
        requires: Required server versions by component, as PEP 440
            specifier sets.
        images: Image references by digest, keyed by step directory.
    """

    name: str
    version: str
    requires: dict[str, str]
    images: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class StepRecord:
    """One step's identity in a release record.

    Attributes:
        name: The step name, which is its directory relative to the root.
        major: The step's major number.
        dir: The step directory, relative to the catalogue root (POSIX).
        content_hash: ``sha256:<64 hex>`` over the step tree.
        images: Image references by digest used by the step.
    """

    name: str
    major: int
    dir: str
    content_hash: str
    images: tuple[str, ...]


@dataclass(frozen=True)
class ReleaseRecord:
    """A catalogue release: the pinned commit and every step's content hash.

    Attributes:
        catalogue: The catalogue name.
        version: The catalogue version.
        commit: The 40-character lowercase hex git commit.
        steps: The step records, in canonical ``(name, major)`` order.
        source: The canonical git URI the release was cut from; empty for a
            ``v1`` record, which does not name one.
    """

    catalogue: str
    version: str
    commit: str
    steps: tuple[StepRecord, ...]
    source: str = ""

    def to_canonical_json(self) -> bytes:
        """Return the canonical JSON encoding of this record.

        Keys are sorted, separators are compact, and steps are ordered by
        ``(name, major)``, so the bytes depend only on the record's content.
        A record without a source is encoded as ``v1``, the form it was
        parsed from.

        Returns:
            The UTF-8 encoded canonical JSON.
        """
        obj: dict[str, Any] = {
            "schema": (
                RELEASE_RECORD_SCHEMA if self.source else RELEASE_RECORD_SCHEMA_V1
            ),
            "catalogue": self.catalogue,
            "version": self.version,
            "commit": self.commit,
            "steps": [
                {
                    "name": step.name,
                    "major": step.major,
                    "dir": step.dir,
                    "content_hash": step.content_hash,
                    "images": list(step.images),
                }
                for step in sorted(self.steps, key=lambda item: (item.name, item.major))
            ],
        }
        if self.source:
            obj["source"] = self.source
        return json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")

    @classmethod
    def from_json(cls, data: bytes) -> ReleaseRecord:
        """Parse and validate a release record from its JSON encoding.

        Args:
            data: The UTF-8 encoded JSON record.

        Returns:
            The validated record, with steps in canonical order.

        Raises:
            ReleaseError: If the bytes are not valid JSON or any field does
                not follow the release record format.
        """
        try:
            text = bytes(data).decode("utf-8")
        except (TypeError, UnicodeDecodeError) as exc:
            raise ReleaseError(f"release record is not valid UTF-8: {exc}") from exc
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise ReleaseError(f"release record is not valid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise ReleaseError("release record: expected a JSON object")
        schema = obj.get("schema")
        if schema == RELEASE_RECORD_SCHEMA:
            keys = _RECORD_KEYS
        elif schema == RELEASE_RECORD_SCHEMA_V1:
            keys = _RECORD_KEYS_V1
        elif "schema" not in obj:
            raise ReleaseError("release record: missing key 'schema'")
        else:
            raise ReleaseError(
                f"release record: schema must be {RELEASE_RECORD_SCHEMA!r} "
                f"or {RELEASE_RECORD_SCHEMA_V1!r}"
            )
        unknown = set(obj) - keys
        if unknown:
            raise ReleaseError(
                f"release record: unknown key {sorted(unknown, key=str)[0]!r}"
            )
        missing = keys - set(obj)
        if missing:
            raise ReleaseError(f"release record: missing key {sorted(missing)[0]!r}")
        source = ""
        if schema == RELEASE_RECORD_SCHEMA:
            source = _parse_source(obj["source"])
        catalogue = obj["catalogue"]
        if not isinstance(catalogue, str) or not _CATALOGUE_NAME_RE.fullmatch(
            catalogue
        ):
            raise ReleaseError(
                "release record: catalogue: must match [a-z0-9][a-z0-9-]*"
            )
        version = obj["version"]
        if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
            raise ReleaseError("release record: version: must be MAJOR.MINOR.PATCH")
        commit = obj["commit"]
        if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
            raise ReleaseError(
                "release record: commit: must be 40 lowercase hex characters"
            )
        steps_value = obj["steps"]
        if not isinstance(steps_value, list):
            raise ReleaseError("release record: steps: must be a list")
        steps: list[StepRecord] = []
        seen: set[tuple[str, int]] = set()
        for index, value in enumerate(steps_value):
            step = cls._step_from_json(value, index)
            key = (step.name, step.major)
            if key in seen:
                raise ReleaseError(
                    f"release record: duplicate step {step.name}@{step.major}"
                )
            seen.add(key)
            steps.append(step)
        steps.sort(key=lambda item: (item.name, item.major))
        return cls(
            catalogue=catalogue,
            version=version,
            commit=commit,
            steps=tuple(steps),
            source=source,
        )

    @staticmethod
    def _step_from_json(value: Any, index: int) -> StepRecord:
        """Validate one step entry of a release record.

        Args:
            value: The parsed JSON value of the step.
            index: The step's position, for error messages.

        Returns:
            The validated step record.

        Raises:
            ReleaseError: If the step does not follow the format.
        """
        where = f"release record: steps[{index}]"
        if not isinstance(value, dict):
            raise ReleaseError(f"{where}: expected a JSON object")
        unknown = set(value) - _STEP_KEYS
        if unknown:
            raise ReleaseError(f"{where}: unknown key {sorted(unknown, key=str)[0]!r}")
        missing = _STEP_KEYS - set(value)
        if missing:
            raise ReleaseError(f"{where}: missing key {sorted(missing)[0]!r}")
        name = value["name"]
        if not isinstance(name, str) or not _is_step_name(name):
            raise ReleaseError(
                f"{where}: name: must be '/'-joined segments of [a-z0-9][a-z0-9_-]*"
            )
        major = value["major"]
        if isinstance(major, bool) or not isinstance(major, int) or major < 1:
            raise ReleaseError(f"{where}: major: must be an integer >= 1")
        directory = value["dir"]
        if not isinstance(directory, str) or not _is_relative_path(directory):
            raise ReleaseError(
                f"{where}: dir: must be a relative POSIX path without '..'"
            )
        content_hash = value["content_hash"]
        if not isinstance(content_hash, str) or not _CONTENT_HASH_RE.fullmatch(
            content_hash
        ):
            raise ReleaseError(
                f"{where}: content_hash: must be 'sha256:' plus 64 lowercase hex"
            )
        images_value = value["images"]
        if not isinstance(images_value, list) or not all(
            isinstance(image, str) for image in images_value
        ):
            raise ReleaseError(f"{where}: images: must be a list of strings")
        for image in images_value:
            if not _IMAGE_REFERENCE_RE.fullmatch(image):
                raise ReleaseError(
                    f"{where}: images: invalid image digest reference {image!r}"
                )
        return StepRecord(
            name=name,
            major=major,
            dir=directory,
            content_hash=content_hash,
            images=tuple(images_value),
        )

    def step(self, name: str, major: int) -> StepRecord:
        """Return the record for ``name@major``.

        Args:
            name: The step name.
            major: The step's major number.

        Returns:
            The matching step record.

        Raises:
            KeyError: If the record has no such step.
        """
        for step in self.steps:
            if step.name == name and step.major == major:
                return step
        raise KeyError(f"step not found in release record: {name}@{major}")


def _parse_source(value: Any) -> str:
    """Validate a v2 record's ``source``: a non-empty canonical git URI."""
    if not isinstance(value, str) or not value:
        raise ReleaseError("release record: source: must be a non-empty string")
    try:
        canonical = canonical_source(value)
    except ValueError as exc:
        raise ReleaseError(f"release record: source: {exc}") from exc
    if canonical != value:
        raise ReleaseError(
            f"release record: source: must be canonical ({canonical!r}, not {value!r})"
        )
    return value


def _is_step_name(name: str) -> bool:
    """Return whether ``name`` is '/'-joined ``[a-z0-9][a-z0-9_-]*`` segments."""
    return bool(name) and all(
        _STEP_SEGMENT_RE.fullmatch(segment) for segment in name.split("/")
    )


def _is_relative_path(value: str) -> bool:
    """Return whether ``value`` is a relative POSIX path without ``..``."""
    if not value or value == ".":
        return False
    posix = PurePosixPath(value)
    windows = PureWindowsPath(value)
    if posix.is_absolute() or windows.is_absolute() or windows.drive or windows.root:
        return False
    return ".." not in posix.parts and ".." not in windows.parts


def _is_excluded_dir(name: str) -> bool:
    """Return whether a directory name is excluded from step discovery."""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in _DISCOVERY_EXCLUDES)


def _read_manifest_yaml(path: Path) -> Any:
    """Read and parse a catalogue.yaml, raising ReleaseError on failure."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReleaseError(f"{path}: cannot read catalogue manifest: {exc}") from exc
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ReleaseError(f"{path}: invalid YAML: {exc}") from exc


def _parse_requires(value: Any, source: Path) -> dict[str, str]:
    """Validate the optional ``requires`` mapping of a manifest."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ReleaseError(f"{source}: requires: must be a mapping")
    requires: dict[str, str] = {}
    for component, specifier in value.items():
        if not isinstance(component, str) or not component:
            raise ReleaseError(
                f"{source}: requires: component names must be non-empty strings"
            )
        if not isinstance(specifier, str):
            raise ReleaseError(f"{source}: requires.{component}: must be a string")
        try:
            SpecifierSet(specifier)
        except InvalidSpecifier as exc:
            raise ReleaseError(
                f"{source}: requires.{component}: invalid PEP 440 specifier: {exc}"
            ) from exc
        requires[component] = specifier
    return requires


def _parse_images(value: Any, source: Path) -> dict[str, tuple[str, ...]]:
    """Validate the optional ``images`` mapping of a manifest."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ReleaseError(f"{source}: images: must be a mapping")
    images: dict[str, tuple[str, ...]] = {}
    for step_dir, references in value.items():
        if not isinstance(step_dir, str) or not _is_relative_path(step_dir):
            raise ReleaseError(
                f"{source}: images: step directory must be a relative POSIX path"
            )
        if not isinstance(references, list) or not all(
            isinstance(reference, str) for reference in references
        ):
            raise ReleaseError(
                f"{source}: images.{step_dir}: must be a list of strings"
            )
        for reference in references:
            if not _IMAGE_REFERENCE_RE.fullmatch(reference):
                raise ReleaseError(
                    f"{source}: images.{step_dir}: invalid image digest "
                    f"reference {reference!r}"
                )
        images[step_dir] = tuple(references)
    return images


def load_catalogue(root: Path) -> CatalogueManifest:
    """Load and validate the ``catalogue.yaml`` at ``root``.

    Args:
        root: The catalogue root directory.

    Returns:
        The parsed manifest.

    Raises:
        ReleaseError: If the manifest is missing, is not valid YAML, or does
            not follow the catalogue format.
    """
    path = Path(root) / "catalogue.yaml"
    data = _read_manifest_yaml(path)
    if not isinstance(data, dict):
        raise ReleaseError(f"{path}: expected a mapping")
    unknown = set(data) - _CATALOGUE_KEYS
    if unknown:
        raise ReleaseError(f"{path}: {sorted(unknown, key=str)[0]!r}: unknown key")
    name = data.get("name")
    if not isinstance(name, str) or not _CATALOGUE_NAME_RE.fullmatch(name):
        raise ReleaseError(f"{path}: name: must match [a-z0-9][a-z0-9-]*")
    version = data.get("version")
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise ReleaseError(f"{path}: version: must be MAJOR.MINOR.PATCH")
    return CatalogueManifest(
        name=name,
        version=version,
        requires=_parse_requires(data.get("requires"), path),
        images=_parse_images(data.get("images"), path),
    )


def _load_step_definition(path: Path) -> StepDefinition:
    """Load a definition, normalising failures to ReleaseError."""
    try:
        return load_definition(path)
    except (OSError, DefinitionError) as exc:
        raise ReleaseError(f"{path}: cannot load step definition: {exc}") from exc


def discover_steps(root: Path) -> list[tuple[str, StepDefinition]]:
    """Find every step definition below ``root``.

    A step directory holds ``definition.yaml`` or ``definitions/*.yaml``.
    Directories matching :data:`contenthash.DEFAULT_EXCLUDES` and ``.git``
    are skipped.  Each definition's ``name`` must be its directory relative
    to ``root``.

    Args:
        root: The catalogue root directory.

    Returns:
        ``(step dir, definition)`` pairs sorted by ``(name, major)``.

    Raises:
        ReleaseError: If a definition cannot be loaded, its name does not
            match its directory, or two definitions have the same
            ``(name, major)``.
    """
    root = Path(root)
    if not root.is_dir():
        raise ReleaseError(f"catalogue root is not a directory: {root}")
    found: dict[tuple[str, int], tuple[str, StepDefinition]] = {}
    sources: dict[tuple[str, int], Path] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if not _is_excluded_dir(name))
        current = Path(dirpath)
        relative_dir = current.relative_to(root).as_posix()
        candidates: list[Path] = []
        if "definition.yaml" in filenames:
            candidates.append(current / "definition.yaml")
        definitions_dir = current / "definitions"
        if definitions_dir.is_dir():
            candidates.extend(sorted(definitions_dir.glob("*.yaml")))
        for candidate in candidates:
            if not candidate.is_file():
                continue
            definition = _load_step_definition(candidate)
            if definition.name != relative_dir:
                raise ReleaseError(
                    f"{candidate}: name {definition.name!r} does not match "
                    f"step directory {relative_dir!r}"
                )
            key = (definition.name, definition.major)
            if key in found:
                raise ReleaseError(
                    f"duplicate step {definition.name}@{definition.major}: "
                    f"{sources[key]} and {candidate}"
                )
            found[key] = (relative_dir, definition)
            sources[key] = candidate
    return [found[key] for key in sorted(found)]


def build_release_record(root: Path, commit: str, source: str = "") -> ReleaseRecord:
    """Build the release record for the catalogue at ``root``.

    Args:
        root: The catalogue root directory.
        commit: The 40-character lowercase hex git commit being released.
        source: The git URI the release is cut from, stored canonical
            (:func:`~gbcommon.catalogue.source.canonical_source`).  Empty
            builds a record without a source, which encodes as ``v1``: the
            server reads an unreleased tree that way.

    Returns:
        The record, with one entry per step definition.

    Raises:
        ReleaseError: If ``commit`` or ``source`` is malformed, the manifest
            or a definition is invalid, or a content hash cannot be computed.
    """
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
        raise ReleaseError("commit must be 40 lowercase hex characters")
    canonical = ""
    if source:
        try:
            canonical = canonical_source(source)
        except ValueError as exc:
            raise ReleaseError(f"source: {exc}") from exc
    root = Path(root)
    manifest = load_catalogue(root)
    records: list[StepRecord] = []
    for step_dir, definition in discover_steps(root):
        images = manifest.images.get(step_dir, ())
        try:
            content_hash = step_content_hash(
                root, step_dir, definition.shared_files, images
            )
        except ContentHashError as exc:
            raise ReleaseError(
                f"cannot hash step {definition.name}@{definition.major}: {exc}"
            ) from exc
        records.append(
            StepRecord(
                name=definition.name,
                major=definition.major,
                dir=step_dir,
                content_hash=content_hash,
                images=tuple(images),
            )
        )
    return ReleaseRecord(
        catalogue=manifest.name,
        version=manifest.version,
        commit=commit,
        steps=tuple(records),
        source=canonical,
    )


def verify_tree(
    root: Path,
    record: ReleaseRecord,
    steps: Iterable[tuple[str, int]] | None = None,
) -> None:
    """Verify that the catalogue tree matches a release record.

    Recomputes the content hash of every recorded step, or only of the given
    ``(name, major)`` pairs, and compares it with the record.

    Args:
        root: The catalogue root directory.
        record: The release record to verify against.
        steps: The ``(name, major)`` pairs to verify; all recorded steps when
            None.

    Raises:
        ReleaseError: If the tree's manifest name or version differs from the
            record, a step is missing from the tree, a requested step is not
            in the record, a step's images differ from the manifest, or a
            content hash differs.  The message names the first offending step.
    """
    root = Path(root)
    manifest = load_catalogue(root)
    if manifest.name != record.catalogue:
        raise ReleaseError(
            f"tree's catalogue.yaml name {manifest.name!r} differs from "
            f"release record catalogue {record.catalogue!r}"
        )
    if manifest.version != record.version:
        raise ReleaseError(
            f"tree's catalogue.yaml version {manifest.version!r} differs from "
            f"release record version {record.version!r}"
        )
    discovered = {
        (definition.name, definition.major): (step_dir, definition)
        for step_dir, definition in discover_steps(root)
    }
    wanted = (
        [(step.name, step.major) for step in record.steps]
        if steps is None
        else list(steps)
    )
    for name, major in wanted:
        try:
            step_record = record.step(name, major)
        except KeyError as exc:
            raise ReleaseError(
                f"step {name}@{major} is not in the release record"
            ) from exc
        if (name, major) not in discovered:
            raise ReleaseError(
                f"step {name}@{major} is missing from the catalogue tree"
            )
        step_dir, definition = discovered[(name, major)]
        declared_images = sorted(set(manifest.images.get(step_dir, ())))
        recorded_images = sorted(set(step_record.images))
        if declared_images != recorded_images:
            raise ReleaseError(
                f"step {name}@{major}: the tree's catalogue.yaml images differ "
                f"from the release record ({declared_images} != {recorded_images})"
            )
        try:
            actual = step_content_hash(
                root, step_dir, definition.shared_files, step_record.images
            )
        except ContentHashError as exc:
            raise ReleaseError(f"step {name}@{major}: {exc}") from exc
        if actual != step_record.content_hash:
            raise ReleaseError(
                f"content hash mismatch for step {name}@{major}: "
                f"record has {step_record.content_hash}, tree has {actual}"
            )
        if step_record.dir != step_dir:
            raise ReleaseError(
                f"step {name}@{major} is in directory {step_dir!r}, "
                f"record says {step_record.dir!r}"
            )
