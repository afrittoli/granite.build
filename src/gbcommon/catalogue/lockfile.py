#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Lock files: the pinned resolutions of a recipe's step references.

A recipe refers to steps by reference (``<namespace>:<step>@<major>``);
resolution picks a concrete release for each reference.  A lock file records
that choice, so a later run can reuse it instead of resolving again: it is
a ``<recipe-name>.lock.yaml`` written next to the recipe::

    version: 1
    steps:
      acme:eval/score@2: {version: 2.4.1, commit: <sha>, content_hash: <hash>, repository: <uri>}

Each entry pins the release's version, git commit, content hash (as
produced by :mod:`gbcommon.catalogue.contenthash`) and the repository it
was resolved from.  :func:`parse_lock` validates a parsed document,
:func:`dump_lock` writes one with a stable ordering (steps sorted by
reference, entry keys in a fixed order), :meth:`LockFile.entry_for` reads
one entry back, and :func:`update` folds fresh resolution hits into a
lock, returning a new one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import yaml

#: The only lock file format version this module reads and writes.
LOCK_VERSION = 1

# The namespace of a reference is a channel name
# (gbcommon.catalogue.channel._CHANNEL_NAME_RE); the patterns are
# duplicated rather than imported so the format modules stay independent.
_NAMESPACE_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_STEP_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
# A major number is >= 1 without leading zeros, so a reference has exactly
# one spelling (no "01" alias of "1").
_MAJOR_RE = re.compile(r"[1-9][0-9]*")
# No leading zeros in a part: a version has exactly one spelling, so no
# "01.2.3" alias of "1.2.3" can exist.
_SEMVER_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_CONTENT_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}")

_TOP_LEVEL_KEYS = frozenset({"version", "steps"})
_ENTRY_KEYS = frozenset({"version", "commit", "content_hash", "repository"})

# Wide enough that a step entry dumped in flow style stays on one line,
# so a longer repository URI cannot re-wrap the document.
_DUMP_WIDTH = 4096


class LockError(ValueError):
    """Raised when a lock file does not follow the lock format."""


def _fail(source: str, field_name: str, message: str) -> None:
    """Raise a :class:`LockError` naming the source and the field."""
    where = f"{source}: {field_name}" if field_name else source
    raise LockError(f"{where}: {message}")


def _is_step_name(name: str) -> bool:
    """Return whether ``name`` is '/'-joined ``[a-z0-9][a-z0-9_-]*`` segments."""
    return bool(name) and all(
        _STEP_SEGMENT_RE.fullmatch(segment) for segment in name.split("/")
    )


def parse_ref(ref: Any, where: str = "step reference") -> "tuple[str, str, int]":
    """Parse a step reference into ``(namespace, step, major)``.

    Args:
        ref: The reference, ``<namespace>:<step>@<major>``, where the
            namespace is a channel name (``[a-z0-9][a-z0-9-]*``), the step
            name is '/'-joined ``[a-z0-9][a-z0-9_-]*`` segments and the
            major number is an integer >= 1 without leading zeros.
        where: The reference's location, for error messages.

    Returns:
        ``(namespace, step, major)``.

    Raises:
        LockError: If ``ref`` is not a well-formed reference; the error
            names the offending field (``ref``, ``namespace``, ``step``
            or ``major``).
    """
    if not isinstance(ref, str):
        _fail(where, "ref", f"must be a string: {ref!r}")
    namespace, colon, rest = ref.partition(":")
    step, at, major = rest.rpartition("@")
    if not colon or not at:
        _fail(where, "ref", f"must be <namespace>:<step>@<major>: {ref!r}")
    if not _NAMESPACE_RE.fullmatch(namespace):
        _fail(
            where,
            "namespace",
            f"must match [a-z0-9][a-z0-9-]*: {namespace!r}",
        )
    if not _is_step_name(step):
        _fail(
            where,
            "step",
            f"must be '/'-joined segments of [a-z0-9][a-z0-9_-]*: {step!r}",
        )
    if not _MAJOR_RE.fullmatch(major):
        _fail(
            where,
            "major",
            f"must be an integer >= 1 without leading zeros: {major!r}",
        )
    return namespace, step, int(major)


@dataclass(frozen=True)
class LockEntry:
    """The pinned release of one step reference.

    Attributes:
        version: The release's ``MAJOR.MINOR.PATCH`` version; its MAJOR
            equals the major number of the reference it is locked for.
        commit: The 40-character lowercase hex git commit of the release.
        content_hash: The release's content hash, ``sha256:<64 hex>`` as
            produced by :func:`gbcommon.catalogue.contenthash
            .step_content_hash`.
        repository: The URI of the repository the release was resolved
            from.
    """

    version: str
    commit: str
    content_hash: str
    repository: str


@dataclass(frozen=True)
class LockHit:
    """One resolved step reference, the input to :func:`update`.

    Attributes:
        ref: The step reference, ``<namespace>:<step>@<major>``.
        version: The resolved release's ``MAJOR.MINOR.PATCH`` version.
        commit: The resolved release's git commit.
        content_hash: The resolved release's content hash.
        repository: The repository the release was resolved from.
    """

    ref: str
    version: str
    commit: str
    content_hash: str
    repository: str


@dataclass(frozen=True)
class LockFile:
    """A parsed lock file.

    Attributes:
        version: The lock file format version, :data:`LOCK_VERSION`.
        steps: The locked entries, by step reference.
    """

    version: int = LOCK_VERSION
    steps: Mapping[str, LockEntry] = field(default_factory=dict)

    def entry_for(self, ref: str) -> LockEntry:
        """Return the entry locked for ``ref``.

        Args:
            ref: The step reference, ``<namespace>:<step>@<major>``.

        Returns:
            The entry pinned for the reference.

        Raises:
            LockError: If ``ref`` is not a well-formed reference.
            KeyError: If no entry is locked for ``ref``.
        """
        parse_ref(ref, "lock")
        try:
            return self.steps[ref]
        except KeyError:
            raise KeyError(f"step reference is not locked: {ref!r}") from None


def _check_entry(entry: LockEntry, where: str, major: int) -> None:
    """Validate one lock entry against the reference it is locked for.

    Args:
        entry: The entry to validate.
        where: The entry's location, for error messages.
        major: The major number of the reference the entry belongs to.

    Raises:
        LockError: If any field of the entry does not follow the lock
            format; the error names the field.
    """
    if not isinstance(entry.version, str) or not _SEMVER_RE.fullmatch(
        entry.version
    ):
        _fail(where, "version", f"must be MAJOR.MINOR.PATCH: {entry.version!r}")
    version_major = int(entry.version.split(".", 1)[0])
    if version_major != major:
        _fail(
            where,
            "version",
            f"major {version_major} differs from the reference major {major}",
        )
    if not isinstance(entry.commit, str) or not _COMMIT_RE.fullmatch(
        entry.commit
    ):
        _fail(where, "commit", "must be 40 lowercase hex characters")
    if not isinstance(entry.content_hash, str) or not _CONTENT_HASH_RE.fullmatch(
        entry.content_hash
    ):
        _fail(
            where,
            "content_hash",
            "must be 'sha256:' plus 64 lowercase hex characters",
        )
    if not isinstance(entry.repository, str) or not entry.repository:
        _fail(where, "repository", "must be a non-empty string")
    if any(
        char.isspace() or char == "\\" or ord(char) < 0x20
        for char in entry.repository
    ):
        _fail(where, "repository", "must not hold whitespace or backslashes")


def _check_lock(lock: LockFile, source: str) -> None:
    """Validate a lock's references and entries.

    Args:
        lock: The lock to validate.
        source: The lock's location, for error messages.

    Raises:
        LockError: If the version, any reference or any entry does not
            follow the lock format; the error names the field.
    """
    if lock.version != LOCK_VERSION:
        _fail(source, "version", f"must be {LOCK_VERSION}")
    for ref in sorted(lock.steps, key=str):
        where = f"{source}: steps.{ref}"
        _, _, major = parse_ref(ref, where)
        _check_entry(lock.steps[ref], where, major)


def parse_lock(data: Any, source: str = "lock.yaml") -> LockFile:
    """Parse and validate a lock file mapping.

    Args:
        data: The parsed ``<recipe-name>.lock.yaml`` mapping.
        source: The name of the source, used in error messages.

    Returns:
        The validated lock.

    Raises:
        LockError: If ``data`` does not follow the lock format; the error
            names the offending field.
    """
    if not isinstance(data, dict):
        _fail(source, "", "expected a mapping")
    unknown = set(data) - _TOP_LEVEL_KEYS
    if unknown:
        _fail(source, sorted(unknown, key=str)[0], "unknown key")
    if "version" not in data:
        _fail(source, "version", "missing")
    version = data["version"]
    if isinstance(version, bool) or not isinstance(version, int):
        _fail(source, "version", f"must be the integer {LOCK_VERSION}")
    if version != LOCK_VERSION:
        _fail(source, "version", f"unsupported lock version: {version}")
    if "steps" not in data:
        _fail(source, "steps", "missing")
    steps_value = data["steps"]
    if not isinstance(steps_value, dict):
        _fail(source, "steps", "must be a mapping of step reference to entry")
    steps: dict[str, LockEntry] = {}
    for ref, value in steps_value.items():
        where = f"{source}: steps.{ref}"
        if not isinstance(value, dict):
            _fail(where, "", "expected a mapping")
        unknown = set(value) - _ENTRY_KEYS
        if unknown:
            _fail(where, sorted(unknown, key=str)[0], "unknown key")
        missing = _ENTRY_KEYS - set(value)
        if missing:
            _fail(where, sorted(missing)[0], "missing")
        steps[ref] = LockEntry(
            version=value["version"],
            commit=value["commit"],
            content_hash=value["content_hash"],
            repository=value["repository"],
        )
    lock = LockFile(version=version, steps=steps)
    _check_lock(lock, source)
    return lock


class _FlowMap(dict):
    """A mapping pyyaml writes in flow style, on a single line."""


class _LockDumper(yaml.SafeDumper):
    """A safe dumper that writes step entries in flow style."""


_LockDumper.add_representer(
    _FlowMap,
    lambda dumper, data: dumper.represent_mapping(
        "tag:yaml.org,2002:map", data, flow_style=True
    ),
)


def dump_lock(lock: LockFile) -> str:
    """Serialise a lock as YAML with a stable ordering.

    The ``version`` key comes first, steps are sorted by reference and
    each entry's keys are written in a fixed order on a single line, so
    two locks with the same content always serialise to the same bytes.

    Args:
        lock: The lock to serialise.

    Returns:
        The YAML document.

    Raises:
        LockError: If the lock does not follow the lock format; the error
            names the offending field.
    """
    _check_lock(lock, "lock")
    steps: dict[str, _FlowMap] = {}
    for ref in sorted(lock.steps):
        entry = lock.steps[ref]
        steps[ref] = _FlowMap(
            version=entry.version,
            commit=entry.commit,
            content_hash=entry.content_hash,
            repository=entry.repository,
        )
    document = {"version": lock.version, "steps": steps}
    return yaml.dump(
        document,
        Dumper=_LockDumper,
        sort_keys=False,
        default_flow_style=False,
        width=_DUMP_WIDTH,
    )


def update(lock: LockFile, hits: Iterable[LockHit]) -> LockFile:
    """Fold resolution hits into a lock, returning a new lock.

    Each hit replaces (or adds) the entry for its reference; entries whose
    references no hit covers are carried over unchanged.  Removing stale
    entries is the caller's business: this function only records what the
    hits resolve.  The input lock is not modified.

    Args:
        lock: The lock being updated.
        hits: The resolved references to record.

    Returns:
        The new lock.

    Raises:
        LockError: If the input lock or any hit does not follow the lock
            format, or one reference is hit twice with different values;
            the error names the offending field.
    """
    _check_lock(lock, "lock")
    fresh: dict[str, LockEntry] = {}
    for index, hit in enumerate(hits):
        where = f"hits[{index}]"
        if not isinstance(hit, LockHit):
            _fail(where, "", "expected a LockHit")
        _, _, major = parse_ref(hit.ref, where)
        entry = LockEntry(
            version=hit.version,
            commit=hit.commit,
            content_hash=hit.content_hash,
            repository=hit.repository,
        )
        _check_entry(entry, where, major)
        if hit.ref in fresh and fresh[hit.ref] != entry:
            _fail(
                where,
                "ref",
                f"{hit.ref!r} is hit twice with different values",
            )
        fresh[hit.ref] = entry
    steps = dict(lock.steps)
    steps.update(fresh)
    return LockFile(version=lock.version, steps=steps)
