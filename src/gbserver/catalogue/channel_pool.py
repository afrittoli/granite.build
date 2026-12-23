#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Resolution of ``space://steps/<channel>:<step>@<major>`` from channels.

A space subscribes to the channels its space.yaml ``channels:`` lists; the
:class:`ChannelPool` serves the steps of those subscriptions from the
server's :class:`~gbserver.catalogue.channel_cache.ChannelCache`.  A lookup
offers the versions the channel's index carried at the index commit the
space accepted — the entry's exact ``versions`` list, or the ``range:``
resolution a refresh of that commit pinned as server state — that the
channel's gate admitted and nobody withdrew, within the narrowing of the
space's subscription; the requested major and the recipe's requirement
(CH-4) narrow the choice further, and a lock entry
(:class:`~gbcommon.catalogue.lockfile.LockEntry`) pins it exactly — at a
version the requirement, when the recipe states one for the reference,
still admits.  The release a lookup picks is the one the last refresh
verified and stored: its signature and the content hash of its tree are
checked again before the hit is returned, without the network.  A release
that is not stored, or no longer verifies, is fetched and verified.  The
signer and repository a release is verified against come from the server's
current cached index, whatever index the space accepted: a key the current
index removed is never used, and a step it no longer lists does not
resolve.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from gbcommon.catalogue.channel import (
    ChannelError,
    ChannelRepository,
    load_channel_index,
)
from gbcommon.catalogue.lockfile import LockEntry
from gbcommon.catalogue.signing import SignatureError
from gbcommon.catalogue.source import same_source
from gbcommon.catalogue.steprelease import ReleaseError, StepReleaseRecord
from gbserver.catalogue.channel_cache import (
    ADMITTED,
    HELD,
    PENDING,
    REJECTED,
    WITHDRAWN,
    ChannelCache,
    ChannelCacheError,
    _carried_keys,
)
from gbserver.catalogue.channel_fetch import (
    StepReleaseFetchError,
    fetch_step_release,
    verify_stored_release,
)
from gbserver.catalogue.channels_config import (
    SpaceChannel,
    accepted_channels,
)
from gbserver.catalogue.errors import CatalogueError, NoSuchStep
from gbserver.catalogue.semver_range import Range
from gbserver.catalogue.semver_range import parse as parse_range
from gbserver.catalogue.semver_range import parse_version
from gbserver.catalogue.store import CatalogueStore, FetchError
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)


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
        location: The location that served the verified copy — the git
            records location, or the OCI or PyPI distribution the channel
            index lists (``git <uri>``, ``oci <base>``, ``pypi <base>``);
            lineage records it.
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
    location: str = ""

    @property
    def major(self) -> int:
        """The release's major number."""
        return int(self.version.split(".", 1)[0])

    def lineage(self) -> Dict[str, Any]:
        """What build lineage records about this step's origin.

        Returns:
            The channel, step name, major, version, commit, content hash,
            repository, step directory and serving location of the release,
            with ``resolution``: ``"channel"``, ``verified``: ``True`` (the
            hit is only returned once the release record verified against
            the step tree) and ``locked``: whether a lock entry pinned the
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
            "location": self.location,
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
        accepted_names: Optional[set[str]] = None,
        state_key: str = "",
    ) -> None:
        """Create the pool; nothing is fetched until the first lookup.

        Args:
            space: The space's name, whose accepted index commits are read.
            accepted: The channels the space subscribes to (its space.yaml
                ``channels:`` list, parsed with
                :func:`gbserver.catalogue.channels_config.parse_space_channels`).
            cache: The server's channel cache.
            accepted_names: The channels the server accepts, when the
                caller knows them.  A subscription outside this set is kept
                (a space with one still loads), but a lookup of it fails
                naming the server's refusal.  None skips the check.
            state_key: What the space's accepted indexes are stored under in
                the cache; the space's name when empty.
        """
        self.space = space
        self._state_key = state_key or space
        self.accepted = list(accepted)
        self.cache = cache
        self._accepted_names = accepted_names
        self._store = CatalogueStore(cache.root)
        self._subscriptions: Dict[str, SpaceChannel] = {
            subscription.name: subscription for subscription in self.accepted
        }

    def subscribes_to(self, channel: str) -> bool:
        """Whether the space subscribes to ``channel``."""
        return channel in self._subscriptions

    def admission_refusal(self, channel: str, step: str, version: str) -> Optional[str]:
        """Why ``version`` of ``step`` is no longer admitted, or None.

        A read-only check against the channel's current admission state,
        for callers that hold an already-resolved release (a running
        build) and need to know whether it is still admitted before they
        use it.  None when it is still admitted.

        Args:
            channel: The channel's name.
            step: The step's name.
            version: The release's version.

        Returns:
            None when the version is still admitted; the withdrawal reason
            when it was withdrawn; a message naming the state otherwise.
        """
        try:
            states = self.cache.admission(channel).get(step, {})
        except ChannelCacheError as exc:
            return str(exc)
        state = states.get(version)
        if state == ADMITTED:
            return None
        if state == WITHDRAWN:
            reason = self.cache.reasons(channel).get(f"{step}/{version}", "")
            return f"channel {channel} withdrew {step} {version}" + (
                f": {reason}" if reason else ""
            )
        if state is None:
            return f"channel {channel} no longer lists {step} {version} as " "admitted"
        return f"channel {channel} holds {step} {version} in state {state!r}"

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
        try:
            return self._lookup(channel, step, major, requirement, locked)
        except ChannelCacheError as exc:
            # A damaged channel state file stops the channel's resolution;
            # reported like any other resolution failure.
            raise CatalogueError(channel, str(exc)) from exc

    def _lookup(
        self,
        channel: str,
        step: str,
        major: Optional[int] = None,
        requirement: Optional[str] = None,
        locked: Optional[LockEntry] = None,
    ) -> ChannelHit:
        """:meth:`lookup` without the damaged-state error mapping."""
        subscription = self._subscription(channel)
        if self._accepted_names is not None and channel not in self._accepted_names:
            raise CatalogueError(
                channel,
                f"space {self.space!r} subscribes to channel {channel!r}, "
                "but this server does not accept it; no step reference to "
                "it can resolve",
            )
        index, index_tree = self._index(channel)
        try:
            index.step(step)
        except KeyError as exc:
            steps = sorted(
                name for repository in index.repositories for name in repository.steps
            )
            raise NoSuchStep(
                channel,
                f"the channel has no step {step!r}; its steps, in the index this "
                f"space accepted, are: {', '.join(steps)}",
            ) from exc
        states = self.cache.admission(channel).get(step, {})
        admitted = sorted(
            (version for version, state in states.items() if state == ADMITTED),
            key=parse_version,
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
                version for version in candidates if parse_version(version)[0] == major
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
                channel,
                step,
                major,
                requirement,
                offered,
                admitted,
                index,
                range_,
            )
        version = max(matched, key=parse_version)
        record, tree, repository, location = self._release(channel, step, version)
        return self._hit(channel, record, tree, repository, location=location)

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
            CatalogueError: When the settings name another source for the
                channel than the one its cached index was accepted at, the
                space accepted no index of the channel, or the accepted
                tree is missing or unreadable.
        """
        self._check_source(channel)
        commit = self.cache.space_commit(self._state_key, channel)
        if not commit:
            update = f"gb space channels update {self.space} {channel}"
            if not self.cache.index_commit(channel):
                raise CatalogueError(
                    channel,
                    "the server never refreshed the channel; a system admin runs: "
                    f"gb channel refresh {channel}, then a space admin runs: {update}",
                )
            raise CatalogueError(
                channel,
                f"space {self.space!r} accepted no index of the channel yet; "
                f"run: {update}",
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

    def _check_source(self, channel: str) -> None:
        """Refuse resolution while the settings name another source.

        The cached index records the uri the channel was accepted at.  When
        the deployment's settings now name another uri for the same channel
        name, the cached index and admission state belong to a channel the
        deployment no longer accepts, so resolution refuses until a refresh
        verifies the channel at the uri now in force.

        Raises:
            CatalogueError: When the recorded uri and the settings' uri for
                the channel's name differ.
        """
        recorded = self.cache.index_uri(channel)
        if not recorded:
            return
        accepted = {entry.name: entry.uri for entry in accepted_channels()}.get(channel)
        if accepted is None or recorded == accepted or same_source(recorded, accepted):
            return
        raise CatalogueError(
            channel,
            f"the channel was accepted at {recorded!r}, but the deployment "
            f"now names {accepted!r} for it; refresh the channel "
            "(gb channel refresh)",
        )

    def _offered(
        self, channel: str, index: Any, index_tree: Path, step: str
    ) -> List[str]:
        """The versions the index offers for ``step``, ascending.

        The list is read from the server's pinned state for the accepted
        index identity — the exact ``versions`` of the index, or the
        ``range:`` resolution a refresh of that commit recorded as server
        state — so a lookup never contacts the step repository and never
        trusts a file inside the fetched tree.  A repository the index does
        not distribute ``step`` from offers nothing; the lookup then
        reports no candidate.

        Raises:
            CatalogueError: When a ``range:`` entry's resolution is not
                pinned for the accepted index identity (an identity cached
                by an older server): fail closed, never fall back to live
                tags.
        """
        try:
            repository, entry = index.step(step)
        except KeyError:
            return []
        commit = self.cache.space_commit(self._state_key, channel)
        pinned = self.cache.pinned_offered(channel, commit)
        if step in pinned:
            return pinned[step]
        if entry.versions:
            return sorted(entry.versions, key=parse_version)
        raise CatalogueError(
            channel,
            f"the accepted index pins no offered versions of {step}; "
            "refresh the channel (gb channel refresh) to record them",
        )

    def _within(self, subscription: SpaceChannel, step: str, version: str) -> bool:
        """Whether the space's narrowing admits ``version`` of ``step``."""
        narrow = subscription.narrow
        if narrow is None:
            return True
        if narrow.steps and step not in narrow.steps:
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
        if version not in offered:
            raise CatalogueError(
                channel,
                f"the lock pins {step} {version}, which the index this space "
                "accepted does not offer; update the lock",
            )
        problem = self._unavailable(channel, index, step, version)
        if problem:
            raise CatalogueError(
                channel, f"the locked {step} {version} {problem}; update the lock"
            )
        if requirement is not None and not _requirement_range(
            channel, requirement
        ).matches(version):
            raise CatalogueError(
                channel,
                f"the lock pins {step} {version}, outside the recipe's "
                f"requirement {requirement}; update the lock",
            )
        record, tree, repository, location = self._release(channel, step, version)
        if record.content_hash != locked.content_hash:
            raise CatalogueError(
                channel,
                f"the lock pins {step} {version} with content hash "
                f"{locked.content_hash}, but its release record has "
                f"{record.content_hash}; update the lock",
            )
        return self._hit(
            channel, record, tree, repository, location=location, locked=True
        )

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
        step: str,
        version: str,
    ) -> "Tuple[StepReleaseRecord, Path, ChannelRepository, str]":
        """The verified step release of one version.

        The repository and signer the release is verified against come from
        the server's *current* cached index, never the one the space
        accepted: a key the current index removed, or a repository it no
        longer lists, is never used at resolution.  The release the last
        refresh verified and stored is used when it still verifies against
        them; this reads no network.  Otherwise the release is read from the
        repository the current index distributes the step from (or its
        ``records`` location), or — when git cannot be reached — from the
        distributions the index lists for the repository, in order.  Every
        copy is verified the same way, with the repository's signer key —
        carried by the current index's tree — and against the step tree at
        the commit the record names, which lands in the shared catalogue
        store.

        Returns:
            ``(record, tree, repository, location)``: the verified record,
            the tree that verified, the repository the current index
            distributes the step from, and the location that served the
            copy.

        Raises:
            CatalogueError: If the server holds no current index of the
                channel, the current index no longer distributes the step,
                or no location serves a copy that verifies.
        """
        current = self.cache.cached_index(channel)
        commit = self.cache.index_commit(channel)
        if current is None or not commit:
            raise CatalogueError(
                channel,
                "the server holds no current index of the channel; "
                "refresh the channel (gb channel refresh)",
            )
        try:
            repository, _entry = current.step(step)
        except KeyError as exc:
            raise CatalogueError(
                channel,
                f"the channel's current index no longer distributes the "
                f"step {step!r}; refresh the channel and update the space's "
                "channels",
            ) from exc
        keys = {
            fingerprint: pem
            for pem, fingerprint in _carried_keys(
                self.cache.index_tree(channel, commit)
            )
        }
        pem = keys.get(repository.signer)
        if pem is None:
            raise CatalogueError(
                channel,
                f"the channel repo carries no key for the signer of "
                f"{repository.uri!r} ({repository.signer!r})",
            )
        stored = self.cache.stored_release(channel, step, version)
        if stored is not None:
            try:
                kept = verify_stored_release(
                    stored, repository, step, version, pem, self._store
                )
                return kept.record, kept.tree, repository, kept.location
            except (FetchError, OSError, ReleaseError, SignatureError) as exc:
                logger.warning(
                    "channel %r: the stored release of %s %s is not used: %s",
                    channel,
                    step,
                    version,
                    exc,
                )
        try:
            fetched = fetch_step_release(
                repository, channel, step, version, pem, self._store
            )
        except StepReleaseFetchError as exc:
            raise CatalogueError(
                channel,
                f"cannot fetch a verifiable release of {step} {version}: {exc}",
            ) from exc
        return fetched.record, fetched.tree, repository, fetched.location

    def _hit(
        self,
        channel: str,
        record: StepReleaseRecord,
        tree: Path,
        repository: ChannelRepository,
        location: str = "",
        locked: bool = False,
    ) -> ChannelHit:
        """The hit of a verified release record, on the tree that verified."""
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
            location=location,
        )

    def _unavailable(self, channel: str, index: Any, step: str, version: str) -> str:
        """Why the space cannot use an offered version, or ``""`` when it can."""
        state = self.cache.admission(channel).get(step, {}).get(version)
        reason = ""
        if state == WITHDRAWN or self._index_withdrawn(index, step, version):
            problem = "is withdrawn"
            reason = self.cache.reasons(channel).get(f"{step}/{version}", "")
        elif state == PENDING:
            problem = "is pending approval"
        elif state == REJECTED:
            problem = "was rejected by the channel's gate"
        elif state == HELD:
            problem = "is held"
            reason = self.cache.held_reasons(channel).get(step, {}).get(version, "")
        elif state != ADMITTED:
            problem = (
                "is not admitted: no refresh has read a release of it that "
                "verifies (gb channel refresh gives the reason)"
            )
        elif not self._within(self._subscriptions[channel], step, version):
            problem = "is excluded by the space's narrowing (narrow: in space.yaml)"
        else:
            return ""
        return problem + (f": {reason}" if reason else "")

    def _no_candidate(
        self,
        channel: str,
        step: str,
        major: Optional[int],
        requirement: Optional[str],
        offered: List[str],
        admitted: List[str],
        index: Any,
        range_: Optional[Range],
    ) -> CatalogueError:
        """The error for a reference no version of the channel serves.

        The message names every offered version that cannot serve the
        reference and why: a withdrawal (with its recorded reason), a
        pending or rejected admission, the space's narrowing, or the
        recipe's requirement.  Approval is suggested only when a version
        is pending; a withdrawn or narrowed version cannot be approved back.
        """
        target = f"{channel}/{step}"
        if major is not None:
            target += f"@{major}"
        if requirement:
            target += f" {requirement}"
        states = self.cache.admission(channel).get(step, {})
        details: List[str] = []
        for version in offered:
            problem = self._unavailable(channel, index, step, version)
            if problem:
                details.append(f"{version} {problem}")
            elif range_ is not None and not range_.matches(version):
                details.append(
                    f"{version} is outside the recipe's requirement {requirement}"
                )
        pending = any(states.get(version) == PENDING for version in offered)
        message = (
            f"no version of {target} in this space: channel {channel} offers "
            f"[{', '.join(offered)}], admitted [{', '.join(admitted)}]"
        )
        if details:
            message += "; " + "; ".join(details)
        if self.cache.index_commit(channel) != self.cache.space_commit(
            self._state_key, channel
        ):
            message += (
                "; the server has a newer index, take it with: gb space "
                f"channels update {self.space} {channel}"
            )
        if pending:
            message += "; a system admin can approve with: gb channel approve"
        return CatalogueError(channel, message)
