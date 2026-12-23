#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Fetching channel indexes and step releases from git, OCI and PyPI.

A channel's index lives in a git repository, but the same signed tree may be
published to an OCI registry (``gb channel push-oci``) or a Python package
index (``gb channel publish-pypi``); an accepted channel's ``uri`` names
either.  A repository's step releases live in git too, but the channel index
may list ``distributions:`` — OCI and PyPI locations the same release
artifacts (``gb step package``) are published to.

This module is the order those locations are tried in, and nothing else:

* a channel index is fetched from its one location (git, OCI or PyPI), with
  every ``channel_mirrors:`` rewrite of it tried first;
* a step release is fetched from git first (its records location, then the
  repository tree), then from each listed distribution in index order, each
  with its mirror rewrites tried first;
* every copy is verified the same way — the release record's signature
  under the repository's signer key, and the tree's content hash against the
  record — whatever served it; a copy that does not verify is refused and
  the next location tried.

The verification a caller does on what this module returns is unchanged: a
channel index tree is read with
:func:`gbcommon.catalogue.channel.load_channel_index` and its signature
checked as from git; a step release comes back as a tree in the catalogue
store that verified against the record — a git fetch's tree under the
``(repository uri, commit)`` key, or, from a distribution copy, the files
the record's content hash covers under a key of that one release, so two
steps of one commit never share a tree.
"""

import hashlib
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import List, Optional, Tuple
from urllib.parse import urlsplit

from gbcommon.catalogue.channel import (
    ChannelDistribution,
    ChannelRepository,
    channel_index_package,
    oci_distribution_target,
    pypi_distribution_package,
)
from gbcommon.catalogue.distribution import (
    CHANNEL_INDEX_TAG,
    DistributionError,
    fetch_latest_wheel,
    fetch_wheel,
    pull_channel_oci,
    pull_step_oci,
    unpack_channel_wheel,
    unpack_step_wheel,
)
from gbcommon.catalogue.signing import SignatureError, verify_blob
from gbcommon.catalogue.source import same_source
from gbcommon.catalogue.steprelease import (
    ReleaseError,
    StepReleaseRecord,
    load_step_definition,
    verify_step_release,
)
from gbserver.catalogue.channels_config import ChannelMirror, channel_mirrors
from gbserver.catalogue.channels_config import mirror_candidates as _candidates
from gbserver.catalogue.store import (
    CatalogueStore,
    FetchError,
    NoRecord,
    fetch_commit_tree,
    fetch_git_record,
    fetch_uri,
    resolve_head,
)


class ChannelIndexFetchError(RuntimeError):
    """Raised when a channel's index cannot be fetched from its location."""


class StepReleaseFetchError(RuntimeError):
    """Raised when no location serves a verifiable copy of a step release.

    Attributes:
        refused: Whether some location answered with something that was
            refused: a copy that does not verify, or a reachable records
            repository without the record.  False when no location could be
            read at all, as in a network outage.
    """

    def __init__(self, message: str, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


@dataclass(frozen=True)
class FetchedIndex:
    """A channel index, fetched and installed in the channel's cache.

    Attributes:
        tree: The channel repository's tree, as the cache serves it.
        identity: What the cached index is: the git commit, or the digest of
            the OCI manifest or PyPI wheel it was unpacked from
            (``sha256-<hex>``); it keys the cache and a space's acceptance.
        location: The location that served the copy, for logs and lineage.
    """

    tree: Path
    identity: str
    location: str


@dataclass(frozen=True)
class FetchedStepRelease:
    """A step release, fetched, verified and installed in the store.

    Attributes:
        record: The verified release record.
        tree: The release's tree in the catalogue store, verified against
            the record: the git fetch's tree under the ``(repository uri,
            commit)`` key, or the covered files a distribution copy
            installed under a key of that one release.
        location: The location that served the copy, for lineage.
        record_json: The record's bytes, exactly as signed.
        signature: The base64 signature over ``record_json``.
    """

    record: StepReleaseRecord
    tree: Path
    location: str
    record_json: bytes
    signature: str


@dataclass(frozen=True)
class StoredStepRelease:
    """A step release a refresh verified, kept beside the admission state.

    Attributes:
        record_json: The record's bytes, exactly as signed.
        signature: The base64 signature over ``record_json``.
        location: The location that served the copy, for lineage.
    """

    record_json: bytes
    signature: str
    location: str


def _channel_location(uri: str) -> "Tuple[str, str]":
    """Split an accepted channel's ``uri`` into ``(kind, location)``.

    ``oci+https://...`` and ``pypi+https://...`` name an OCI repository or a
    simple index the signed index is published to; anything else is a git
    repository URI, fetched as today.

    Raises:
        ChannelIndexFetchError: If an ``oci+``/``pypi+`` URI names no
            location.
    """
    lower = uri.lower()
    for prefix in ("oci+", "pypi+"):
        if lower.startswith(prefix):
            rest = uri[len(prefix) :].strip()
            if not rest:
                raise ChannelIndexFetchError(
                    f"the channel uri {uri!r} names no location"
                )
            return prefix[:-1], rest
    return "git", uri


def _install_tree(source: Path, target: Path) -> Path:
    """Move a fetched tree to ``target``, keeping an existing one.

    The copy is staged next to its final place and renamed into it, so a
    reader never sees a partial tree; when another process installed the
    same target first, theirs is kept.
    """
    if target.is_dir():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=target.parent, prefix=".install-"))
    try:
        staged = work / "tree"
        shutil.copytree(source, staged, symlinks=True)
        try:
            os.rename(staged, target)
        except OSError:
            if not target.is_dir():
                raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return target


def fetch_channel_index(
    name: str,
    uri: str,
    index_dir: Path,
    mirrors: Optional[List[ChannelMirror]] = None,
) -> FetchedIndex:
    """Fetch a channel's current index into ``index_dir/<identity>``.

    Args:
        name: The channel's name (the PyPI package is derived from it).
        uri: The accepted channel's URI: a git repository, ``oci+<registry
            base>/<repository>`` (the tag is :data:`CHANNEL_INDEX_TAG`) or
            ``pypi+<simple index base>`` (the newest wheel of the channel's
            package).
        index_dir: The directory cached index trees live under (the channel
            cache's ``index/``).
        mirrors: The mirror rules; the setting's when None.

    Returns:
        The fetched index, installed under its identity.

    Raises:
        ChannelIndexFetchError: If no candidate location serves a copy.
    """
    if mirrors is None:
        mirrors = channel_mirrors()
    kind, location = _channel_location(uri)
    index_dir = Path(index_dir)
    errors: List[str] = []
    for candidate in _candidates(location, mirrors):
        label = f"{kind} {candidate}"
        try:
            if kind == "git":
                fetched = fetch_uri(candidate)
                commit = resolve_head(fetched)
                tree = index_dir / commit
                fetch_commit_tree(fetched, commit, tree)
                return FetchedIndex(tree=tree, identity=commit, location=label)
            if kind == "oci":
                parts = urlsplit(candidate)
                repository = parts.path.strip("/")
                if not repository:
                    raise DistributionError(
                        f"the channel uri {uri!r} names no OCI repository"
                    )
                registry = f"{parts.scheme}://{parts.netloc}"
                work = _scratch()
                try:
                    source, digest = pull_channel_oci(
                        registry, repository, CHANNEL_INDEX_TAG, work
                    )
                    identity = digest.replace(":", "-", 1)
                    tree = _install_tree(source, index_dir / identity)
                finally:
                    shutil.rmtree(work, ignore_errors=True)
                return FetchedIndex(tree=tree, identity=identity, location=label)
            # pypi
            work = _scratch()
            try:
                package = channel_index_package(name)
                wheel = fetch_latest_wheel(candidate, package, work)
                identity = "sha256-" + hashlib.sha256(wheel.read_bytes()).hexdigest()
                target = index_dir / identity
                if target.is_dir():
                    tree = target
                else:
                    tree = _install_tree(
                        unpack_channel_wheel(wheel, work / "unpacked"), target
                    )
            finally:
                shutil.rmtree(work, ignore_errors=True)
            return FetchedIndex(tree=tree, identity=identity, location=label)
        except (DistributionError, FetchError) as exc:
            errors.append(f"{label}: {exc}")
    raise ChannelIndexFetchError("; ".join(errors) or f"cannot fetch {uri}")


def _scratch() -> Path:
    """A fresh scratch directory (the caller removes it)."""
    return Path(tempfile.mkdtemp(prefix="gb-channel-"))


def _check_record_identity(
    record: StepReleaseRecord,
    repository: ChannelRepository,
    step: str,
    version: str,
) -> None:
    """Check that a fetched record is the ``(step, version, repository)`` asked for.

    Raises:
        ReleaseError: If the record names another step, version or source.
    """
    if record.step != step or record.version != version:
        raise ReleaseError(
            f"the record names {record.step} {record.version}, not " f"{step} {version}"
        )
    if not same_source(record.source, repository.uri):
        raise ReleaseError(
            f"the record names source {record.source!r}, not the "
            f"repository {repository.uri!r}"
        )


def _verify_step_copy(
    record_json: bytes,
    signature: str,
    pem: bytes,
    tree_root: Path,
    repository: ChannelRepository,
    step: str,
    version: str,
) -> StepReleaseRecord:
    """Verify a fetched copy of a step release, whatever served it.

    Raises:
        ReleaseError: If the record names another step, version or source.
        SignatureError: If the signature does not verify under the key.
    """
    record = StepReleaseRecord.from_json(record_json)
    _check_record_identity(record, repository, step, version)
    return verify_step_release(record_json, signature, pem, tree_root)


def _step_tree_key(record: StepReleaseRecord) -> str:
    """The store key of a step's tree installed from a distribution copy.

    The key names the commit and the content hash of exactly one verified
    release, so two steps released at one commit never share a stored tree
    (a copy of one step cannot plant files under another step's directory),
    while a git fetch of the same commit, keyed by the commit alone, works
    next to it.
    """
    return f"{record.commit}+{record.content_hash[len('sha256:') :]}"


def _stage_step_tree(source: Path, record: StepReleaseRecord, work: Path) -> Path:
    """Stage the files a step release's content hash covers, and nothing else.

    Only the step directory and the shared files the step's definition
    declares are staged, at their repository-relative paths: those are the
    files the record's content hash covers, so a file a distribution copy
    carries besides them (a planted copy of another step, say) is never
    installed in the store.

    Args:
        source: The verified distribution copy's tree (a repository root).
        record: The release record verified against ``source``.
        work: A scratch directory the staged tree is created in.

    Returns:
        The staged tree's directory.

    Raises:
        ReleaseError: If the step's definition cannot be loaded from the
            verified tree.
    """
    definition = load_step_definition(source, record.dir)
    staged = work / "covered"
    staged.mkdir()
    step_posix = PurePosixPath(record.dir)
    shutil.copytree(
        source.joinpath(*step_posix.parts),
        staged.joinpath(*step_posix.parts),
        symlinks=True,
    )
    for shared in definition.shared_files:
        relative = PurePosixPath(shared)
        if relative == step_posix or step_posix in relative.parents:
            continue  # staged with the step directory already
        origin = source.joinpath(*relative.parts)
        target = staged.joinpath(*relative.parts)
        if origin.is_dir():
            shutil.copytree(origin, target, symlinks=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(origin, target)
    return staged


def _stored_trees(
    store: CatalogueStore, repo_uri: str, record: StepReleaseRecord
) -> List[Path]:
    """The store's candidate trees of a record: the git fetch, then the copy.

    A git fetch of the record's commit lands under the commit key; a
    distribution copy lands under the per-step key.  Either may hold the
    verified tree, so both are candidates, in that order.
    """
    trees = []
    for key in (record.commit, _step_tree_key(record)):
        tree = store.tree_dir(repo_uri, key)
        if tree.is_dir():
            trees.append(tree)
    return trees


def verify_stored_release(
    stored: StoredStepRelease,
    repository: ChannelRepository,
    step: str,
    version: str,
    pem: bytes,
    store: CatalogueStore,
) -> FetchedStepRelease:
    """Verify a stored step release against the store's tree, off the network.

    The checks are those of a fetched copy: the signature under the
    repository's signer key, the record's identity, and the content hash of
    a tree the catalogue store holds for the record's commit (the git
    fetch's, or the one a distribution copy installed).

    Args:
        stored: The stored release.
        repository: The repository the channel distributes the step from.
        step: The step's name.
        version: The release's version.
        pem: The repository signer's public key, carried by the channel.
        store: The catalogue store holding the tree.

    Returns:
        The verified release, its tree the one that verified.

    Raises:
        FetchError: If the store holds no tree of the record's commit.
        OSError: If a stored tree cannot be read and no other matches.
        ReleaseError: If the record names another release, or no stored
            tree matches it.
        SignatureError: If the signature does not verify under the key.
    """
    verify_blob(stored.record_json, stored.signature, pem)
    record = StepReleaseRecord.from_json(stored.record_json)
    _check_record_identity(record, repository, step, version)
    repo_uri = fetch_uri(repository.uri)
    trees = _stored_trees(store, repo_uri, record)
    if not trees:
        raise FetchError(f"the store holds no tree of {record.commit}")
    failure: Optional[Exception] = None
    for tree in trees:
        try:
            verify_step_release(stored.record_json, stored.signature, pem, tree)
        except (OSError, ReleaseError) as exc:
            failure = exc
            continue
        return FetchedStepRelease(
            record=record,
            tree=tree,
            location=stored.location,
            record_json=stored.record_json,
            signature=stored.signature,
        )
    assert failure is not None
    raise failure


def fetch_step_release(
    repository: ChannelRepository,
    channel: str,
    step: str,
    version: str,
    pem: bytes,
    store: CatalogueStore,
    mirrors: Optional[List[ChannelMirror]] = None,
) -> FetchedStepRelease:
    """Fetch and verify one step release, trying every location in order.

    The git location comes first: the record from the repository's records
    location (or the repository itself), the tree from the repository at the
    commit the record names.  Then every distribution the channel index
    lists, in index order — an OCI artifact or a wheel carrying the same
    tree, record and signature.  Each location's mirror rewrites are tried
    before the location itself.  A copy that cannot be fetched, or whose
    record does not verify against the repository's signer key or whose
    tree's content hash does not match the record, is refused and the next
    location tried; the first verifiable copy wins.  A git copy's tree lands
    in the store under the ``(repository uri, commit)`` key; a distribution
    copy installs only the files the record's content hash covers, under a
    key of that one release.  The installed tree is verified before it is
    returned, and a stored tree that no longer verifies is replaced.

    Args:
        repository: The repository the channel distributes the step from.
        channel: The channel's name (the PyPI package is derived from it).
        step: The step's name.
        version: The release's version.
        pem: The repository signer's public key, carried by the channel.
        store: The catalogue store the tree is installed in.
        mirrors: The mirror rules; the setting's when None.

    Returns:
        The verified release, its tree in the store, and the location that
        served the copy.

    Raises:
        StepReleaseFetchError: If no location serves a verifiable copy; the
            message joins every location's failure, and ``refused`` says
            whether any of them answered.
    """
    if mirrors is None:
        mirrors = channel_mirrors()
    errors: List[str] = []
    refused = False
    repo_uri = fetch_uri(repository.uri)

    # ── git: the records location, then the repository tree ─────────────
    records_base = repository.records or repository.uri
    for candidate in _candidates(records_base, mirrors):
        label = f"git {candidate}"
        answered = False
        try:
            record_json, signature = fetch_git_record(
                fetch_uri(candidate), step, version
            )
            answered = True
            checked = StepReleaseRecord.from_json(record_json)
            _check_record_identity(checked, repository, step, version)
            locations = [fetch_uri(c) for c in _candidates(repository.uri, mirrors)]
            store.fetch(repo_uri, checked.commit, locations=locations)
            tree = store.tree_dir(repo_uri, checked.commit)
            try:
                record = verify_step_release(record_json, signature, pem, tree)
            except (OSError, ReleaseError):
                # Either the stored tree is damaged or the record is wrong.
                # Fetch the commit again into a scratch store, and replace
                # the stored tree only by one that verifies: other steps
                # released at this commit use it too.
                with tempfile.TemporaryDirectory(
                    prefix="gb-step-tree-", ignore_cleanup_errors=True
                ) as scratch:
                    fresh = CatalogueStore(Path(scratch))
                    fresh.fetch(repo_uri, checked.commit, locations=locations)
                    source = fresh.tree_dir(repo_uri, checked.commit)
                    record = verify_step_release(record_json, signature, pem, source)
                    tree = store.replace_tree(repo_uri, checked.commit, source)
        except (
            DistributionError,
            FetchError,
            OSError,
            ReleaseError,
            SignatureError,
        ) as exc:
            errors.append(f"{label}: {exc}")
            # An error of this server's disk says nothing about the release.
            answered = answered and not isinstance(exc, OSError)
            refused = refused or answered or isinstance(exc, NoRecord)
            continue
        return FetchedStepRelease(
            record=record,
            tree=store.tree_dir(repo_uri, record.commit),
            location=label,
            record_json=record_json,
            signature=signature,
        )

    # ── distributions, in index order ───────────────────────────────────
    for distribution in repository.distributions:
        for base in _candidates(distribution.base, mirrors):
            label = f"{distribution.type} {base}"
            work = _scratch()
            try:
                if distribution.type == "oci":
                    registry, repository_path, tag = oci_distribution_target(
                        ChannelDistribution(type="oci", base=base), step, version
                    )
                    bundle = pull_step_oci(registry, repository_path, tag, work)
                    record_json, signature, source = (
                        bundle.record_json,
                        bundle.signature,
                        bundle.tree,
                    )
                else:
                    package = pypi_distribution_package(channel, step)
                    wheel = fetch_wheel(base, package, version, work)
                    bundle = unpack_step_wheel(wheel, work / "unpacked")
                    record_json, signature, source = (
                        bundle.record_json,
                        bundle.signature,
                        bundle.tree,
                    )
                record = _verify_step_copy(
                    record_json, signature, pem, source, repository, step, version
                )
                # Only the files the record's content hash covers are
                # installed, under a key of this one release, and the
                # installed tree is verified before it is returned: a
                # stored tree that no longer verifies is replaced.
                staged = _stage_step_tree(source, record, work)
                key = _step_tree_key(record)
                tree = store.install_tree(repo_uri, key, staged)
                try:
                    verify_step_release(record_json, signature, pem, tree)
                except (OSError, ReleaseError):
                    tree = store.replace_tree(repo_uri, key, staged)
                    verify_step_release(record_json, signature, pem, tree)
            except (
                DistributionError,
                FetchError,
                OSError,
                ReleaseError,
                SignatureError,
            ) as exc:
                errors.append(f"{label}: {exc}")
                refused = refused or isinstance(exc, (ReleaseError, SignatureError))
                continue
            finally:
                shutil.rmtree(work, ignore_errors=True)
            return FetchedStepRelease(
                record=record,
                tree=tree,
                location=label,
                record_json=record_json,
                signature=signature,
            )

    if errors:
        raise StepReleaseFetchError("; ".join(errors), refused=refused)
    raise StepReleaseFetchError(
        f"no location serves {step} {version}: git is unreachable and the "
        "channel index lists no distribution for "
        f"{repository.uri!r}"
    )
