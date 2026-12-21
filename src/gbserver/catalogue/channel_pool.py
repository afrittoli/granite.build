#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Resolution of ``space://steps/<channel>:<step>@<major>`` from channels.

A space subscribes to the channels its space.yaml ``channels:`` lists; the
:class:`ChannelPool` serves the steps of those subscriptions from the
server's :class:`~gbserver.catalogue.channel_cache.ChannelCache`.  A lookup
offers the versions the channel's index carried at the index commit the
space accepted — the entry's exact ``versions`` list, or the ``range:``
resolution a refresh of that commit pinned beside the tree — that the
channel's gate admitted and nobody withdrew, within the narrowing of the
space's subscription; the requested major and the recipe's requirement
(CH-4) narrow the choice further, and a lock entry
(:class:`~gbcommon.catalogue.lockfile.LockEntry`) pins it exactly — at a
version the requirement, when the recipe states one for the reference,
still admits.  The step tree of the release a lookup picks is fetched and
its content hash verified before the hit is returned.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gbcommon.catalogue.channel import ChannelError, load_channel_index
from gbcommon.catalogue.lockfile import LockEntry
from gbcommon.catalogue.signing import SignatureError
from gbcommon.catalogue.source import same_source
from gbcommon.catalogue.steprelease import (
    ReleaseError,
    StepReleaseRecord,
    verify_step_release,
)
from gbserver.catalogue.channel_cache import (
    ADMITTED,
    WITHDRAWN,
    ChannelCache,
    _carried_keys,
    pinned_offered_versions,
)
from gbserver.catalogue.channels_config import SpaceChannel
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.semver_range import Range, parse_version
from gbserver.catalogue.semver_range import parse as parse_range
from gbserver.catalogue.store import (
    CatalogueStore,
    FetchError,
    fetch_git_record,
    fetch_uri,
)


def _requirement_range(channel: str, requirement: str) -> Range:
    """Parse a requirement range, or refuse it naming the channel.

    Raises:
        CatalogueError: When ``requirement`` is not a version range the
            parser accepts.
    """
    try:
        return parse_range(requirement)
    except ValueError as exc:
        raise CatalogueError(
            channel, f"invalid requirement {requirement!r}: {exc}"
        ) from exc


@dataclass(frozen=True)
class ChannelHit:
    """A step version resolved from a channel.

    Attributes:
        channel: The channel the step resolved from.
        step: The step's name.
        version: The release's ``MAJOR.MINOR.PATCH`` version.
        repository: The URI of the repository the release was cut from.
        commit: The release's git commit.
        dir: The step directory, relative to the repository root (POSIX).
        content_hash: ``sha256:<64 hex>`` over the step tree, as verified.
        path: The local checkout of the step tree at ``commit`` (the step
            directory inside the fetched repository tree).
        tree: The repository tree at ``commit``, in the catalogue store.
        images: The image references by digest the release record carries.
        locked: Whether a lock entry pinned the release (lineage records
            it, so ``gb build lineage`` can tell a locked resolution from a
            fresh one).
    """

    channel: str
    step: str
    version: str
    repository: str
    commit: str
    dir: str
    content_hash: str
    path: Path
    tree: Path
    images: Tuple[str, ...] = ()
    locked: bool = False

    @property
    def major(self) -> int:
        """The release's major number."""
        return int(self.version.split(".", 1)[0])

    def lineage(self) -> Dict[str, Any]:
        """What build lineage records about this step's origin.

        Returns:
            The channel, step name, major, version, commit, content hash,
            repository and step directory of the release, with
            ``resolution``: ``"channel"``, ``verified``: ``True`` (the hit
            is only returned once the release record verified against the
            step tree) and ``locked``: whether a lock entry pinned the
            release.
        """
        return {
            "resolution": "channel",
            "channel": self.channel,
            "step": self.step,
            "major": self.major,
            "version": self.version,
            "commit": self.commit,
            "content_hash": self.content_hash,
            "repository": self.repository,
            "dir": self.dir,
            "verified": True,
            "locked": self.locked,
        }


class ChannelPool:
    """The channels one space subscribes to, served from the channel cache.

    A pool lives as long as the space it was made for (one build run, or one
    validation).  Every lookup reads the channel's index at the index commit
    the space accepted — never the server's freshly cached one — so a build
    sees the versions its space signed up for, however often the server
    refreshes.
    """

    def __init__(
        self,
        space: str,
        accepted: List[SpaceChannel],
        cache: ChannelCache,
    ) -> None:
        """Create the pool; nothing is fetched until the first lookup.

        Args:
            space: The space's name, whose accepted index commits are read.
            accepted: The channels the space subscribes to (its space.yaml
                ``channels:`` list, parsed with
                :func:`gbserver.catalogue.channels_config.parse_space_channels`).
            cache: The server's channel cache.
        """
        self.space = space
        self.accepted = list(accepted)
        self.cache = cache
        self._store = CatalogueStore(cache.root)
        self._subscriptions: Dict[str, SpaceChannel] = {
            subscription.name: subscription for subscription in self.accepted
        }

    def subscribes_to(self, channel: str) -> bool:
        """Whether the space subscribes to ``channel``."""
        return channel in self._subscriptions

    def lookup(
        self,
        channel: str,
        step: str,
        major: Optional[int] = None,
        requirement: Optional[str] = None,
        locked: Optional[LockEntry] = None,
    ) -> ChannelHit:
        """Find the newest version of ``step`` the channel offers the space.

        The candidates are the versions the channel's index carried at the
        index commit the space accepted, that the channel's gate admitted
        and nobody withdrew, within the narrowing of the space's
        subscription.  The major of the reference and the requirement range
        narrow them further; the newest survivor wins.  A locked entry pins
        the version exactly, when it is still a candidate, inside the
        requirement and its content hash still matches the release record.

        Args:
            channel: The channel's name (the namespace of the reference).
            step: The step's name.
            major: The major the reference asks for, or None for the highest.
            requirement: A version range string the version must satisfy,
                or None.
            locked: The lock entry pinned for the reference, or None.

        Returns:
            The release the reference resolves to, its step tree fetched
            and its content hash verified.

        Raises:
            CatalogueError: If the space subscribes to no such channel, the
                space accepted no index of it, no version is a candidate, or
                the release record of the chosen version cannot be fetched
                or verified.
        """
        subscription = self._subscription(channel)
        index, index_tree = self._index(channel)
        states = self.cache.admission(channel).get(step, {})
        admitted = sorted(
            version for version, state in states.items() if state == ADMITTED
        )
        offered = self._offered(channel, index, index_tree, step)
        candidates = [
            version
            for version in offered
            if states.get(version) == ADMITTED
            and self._within(subscription, step, version)
        ]
        if major is not None:
            candidates = [
                version
                for version in candidates
                if parse_version(version)[0] == major
            ]
        range_: Optional[Range] = None
        if requirement is not None:
            range_ = _requirement_range(channel, requirement)
        if locked is not None:
            return self._locked(
                channel,
                index,
                index_tree,
                step,
                locked,
                offered,
                candidates,
                requirement,
            )
        matched = [
            version
            for version in candidates
            if range_ is None or range_.matches(version)
        ]
        if not matched:
            raise self._no_candidate(
                channel, step, major, requirement, offered, admitted
            )
        version = max(matched, key=parse_version)
        record = self._release(channel, index, index_tree, step, version)
        return self._hit(channel, index, record)

    # ── lookup pieces ────────────────────────────────────────────────────

    def _subscription(self, channel: str) -> SpaceChannel:
        """The space's subscription of ``channel``.

        Raises:
            CatalogueError: When the space subscribes to no such channel;
                the message names the subscriptions.
        """
        subscription = self._subscriptions.get(channel)
        if subscription is None:
            listed = ", ".join(sorted(self._subscriptions)) or "none"
            raise CatalogueError(
                channel,
                f"space {self.space!r} subscribes to no channel {channel!r} "
                f"(subscriptions: {listed})",
            )
        return subscription

    def _index(self, channel: str) -> Tuple[Any, Path]:
        """The channel's index at the commit the space accepted, and its tree.

        Raises:
            CatalogueError: When the space accepted no index of the channel,
                or the accepted tree is missing or unreadable.
        """
        commit = self.cache.space_commit(self.space, channel)
        if not commit:
            raise CatalogueError(
                channel,
                f"space {self.space!r} accepted no index of the channel yet; "
                "run: gb space channels update",
            )
        tree = self.cache.index_tree(channel, commit)
        if not tree.is_dir():
            raise CatalogueError(
                channel,
                f"the accepted index at {commit} is not in the cache; "
                "refresh the channel",
                "",
                commit,
            )
        try:
            index = load_channel_index(tree)
        except ChannelError as exc:
            raise CatalogueError(
                channel,
                f"cannot parse the accepted index at {commit}: {exc}",
                "",
                commit,
            ) from exc
        return index, tree

    def _offered(
        self, channel: str, index: Any, index_tree: Path, step: str
    ) -> List[str]:
        """The versions the index offers for ``step``, ascending.

        The list is read from the accepted index tree alone — the exact
        ``versions`` of the index, or the ``range:`` resolution a refresh of
        that commit pinned beside it — so a lookup never contacts the step
        repository.  A repository the index does not distribute ``step``
        from offers nothing; the lookup then reports no candidate.

        Raises:
            CatalogueError: When a ``range:`` entry's resolution is not
                pinned beside the accepted tree (a tree cached by an older
                server): fail closed, never fall back to live tags.
        """
        try:
            repository, entry = index.step(step)
        except KeyError:
            return []
        pinned = pinned_offered_versions(index_tree)
        if step in pinned:
            return pinned[step]
        if entry.versions:
            return sorted(entry.versions)
        raise CatalogueError(
            channel,
            f"the accepted index pins no offered versions of {step}; "
            "refresh the channel (gb channel refresh) to record them",
        )

    def _within(
        self, subscription: SpaceChannel, step: str, version: str
    ) -> bool:
        """Whether the space's narrowing admits ``version`` of ``step``."""
        narrow = subscription.narrow
        if narrow is None:
            return True
        if step not in narrow.steps:
            return False
        cap = narrow.caps.get(step)
        return cap is None or cap.matches(version)

    def _locked(
        self,
        channel: str,
        index: Any,
        index_tree: Path,
        step: str,
        locked: LockEntry,
        offered: List[str],
        candidates: List[str],
        requirement: Optional[str] = None,
    ) -> ChannelHit:
        """Resolve through a lock entry: exactly its version, or an error.

        The locked version must still be a candidate before the requirement
        filter (the index the space accepted offers it, the gate admitted it
        and nobody withdrew it, the narrowing admits it), inside the
        requirement the recipe states for the reference, when it states one,
        and its content digest must match the release record.

        Raises:
            CatalogueError: Naming the withdrawal when the locked version
                was withdrawn; naming the lock when it no longer matches
                what the channel offers the space, when its version is
                outside the recipe's requirement, or its content hash
                differs from the release record's.
        """
        version = locked.version
        if version in offered and version not in candidates:
            states = self.cache.admission(channel).get(step, {})
            index_withdrawn = self._index_withdrawn(index, step, version)
            if states.get(version) == WITHDRAWN or index_withdrawn:
                reason = self.cache.reasons(channel).get(f"{step}/{version}", "")
                raise CatalogueError(
                    channel,
                    f"the locked {step} {version} is withdrawn"
                    + (f": {reason}" if reason else "")
                    + "; update the lock",
                )
        if version not in candidates:
            raise CatalogueError(
                channel,
                f"the lock pins {step} {version}, which the channel no "
                "longer offers this space as an admitted version; update "
                "the lock or approve with: gb space channels update / "
                "gb channel approve",
            )
        if requirement is not None and not _requirement_range(
            channel, requirement
        ).matches(version):
            raise CatalogueError(
                channel,
                f"the lock pins {step} {version}, outside the recipe's "
                f"requirement {requirement}; update the lock",
            )
        record = self._release(channel, index, index_tree, step, version)
        if record.content_hash != locked.content_hash:
            raise CatalogueError(
                channel,
                f"the lock pins {step} {version} with content hash "
                f"{locked.content_hash}, but its release record has "
                f"{record.content_hash}; update the lock",
            )
        return self._hit(channel, index, record, locked=True)

    @staticmethod
    def _index_withdrawn(index: Any, step: str, version: str) -> bool:
        """Whether the index's entry for ``step`` lists ``version`` withdrawn."""
        try:
            _repository, entry = index.step(step)
        except KeyError:
            return False
        return version in entry.withdrawn

    def _release(
        self,
        channel: str,
        index: Any,
        index_tree: Path,
        step: str,
        version: str,
    ) -> StepReleaseRecord:
        """Fetch and verify the step release record of one version.

        The record is read from the repository the channel's index
        distributes the step from (or its ``records`` location), verified
        with the repository's signer key — carried by the channel repo
        whose index the space accepted — and checked against the step
        repo's tree at the commit the record names, which lands in the
        shared catalogue store.

        Raises:
            CatalogueError: If the record cannot be fetched or verified.
        """
        try:
            repository, _entry = index.step(step)
        except KeyError as exc:
            raise CatalogueError(
                channel, f"the channel offers no step {step!r}"
            ) from exc
        keys = {fingerprint: pem for pem, fingerprint in _carried_keys(index_tree)}
        pem = keys.get(repository.signer)
        if pem is None:
            raise CatalogueError(
                channel,
                f"the channel repo carries no key for the signer of "
                f"{repository.uri!r} ({repository.signer!r})",
            )
        records_uri = fetch_uri(repository.records or repository.uri)
        try:
            record_json, signature = fetch_git_record(records_uri, step, version)
        except FetchError as exc:
            raise CatalogueError(
                channel,
                f"cannot fetch the release record of {step} {version}: {exc}",
            ) from exc
        try:
            record = StepReleaseRecord.from_json(record_json)
            if record.step != step or record.version != version:
                raise ReleaseError(
                    f"the record names {record.step} {record.version}, not "
                    f"{step} {version}"
                )
            if not same_source(record.source, repository.uri):
                raise ReleaseError(
                    f"the record names source {record.source!r}, not the "
                    f"repository {repository.uri!r}"
                )
            self._store.fetch(fetch_uri(repository.uri), record.commit)
            record = verify_step_release(
                record_json,
                signature,
                pem,
                self._store.tree_dir(fetch_uri(repository.uri), record.commit),
            )
        except (SignatureError, ReleaseError, FetchError) as exc:
            raise CatalogueError(
                channel,
                f"the release record of {step} {version} does not verify: {exc}",
            ) from exc
        return record

    def _hit(
        self,
        channel: str,
        index: Any,
        record: StepReleaseRecord,
        locked: bool = False,
    ) -> ChannelHit:
        """The hit of a verified release record."""
        repository, _entry = index.step(record.step)
        tree = self._store.tree_dir(fetch_uri(repository.uri), record.commit)
        return ChannelHit(
            channel=channel,
            step=record.step,
            version=record.version,
            repository=repository.uri,
            commit=record.commit,
            dir=record.dir,
            content_hash=record.content_hash,
            path=tree / record.dir,
            tree=tree,
            images=tuple(record.images),
            locked=locked,
        )

    def _no_candidate(
        self,
        channel: str,
        step: str,
        major: Optional[int],
        requirement: Optional[str],
        offered: List[str],
        admitted: List[str],
    ) -> CatalogueError:
        """The error for a reference no version of the channel serves."""
        target = f"{channel}/{step}"
        if major is not None:
            target += f"@{major}"
        if requirement:
            target += f" {requirement}"
        return CatalogueError(
            channel,
            f"no version of {target} in this space: channel {channel} offers "
            f"[{', '.join(offered)}], admitted [{', '.join(admitted)}]; "
            "update or approve with: gb space channels update / "
            "gb channel approve",
        )
