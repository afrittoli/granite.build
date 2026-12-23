#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The server's cache of the channels it accepts, and their admission state.

A channel (see :mod:`gbcommon.catalogue.channel`) is a signed index of the
step versions it distributes.  The server does not trust the index alone:
:func:`ChannelCache.refresh` fetches the channel repo, verifies
``channel.yaml`` against the fingerprints the deployment accepted, checks
that no other accepted channel claims the same repository or name, and only
then records the index and decides, through the channel's gate
(:func:`gbserver.catalogue.channels_config.admit_decision`), how every new
step version is admitted.  A refresh that fails anywhere before that keeps
the previous cached index.  Every refresh also re-verifies the release
record of every admitted version against the currently trusted keys: one
that no longer verifies is moved to the ``held`` state, with a reason
recorded — it is not admitted (no resolution serves it) and not withdrawn
(an approval that re-verifies it brings it back).

Every read-modify-write of a channel's state — a refresh recording a new
index, an approval, a withdrawal — runs under an exclusive lock file per
channel, so concurrent API calls cannot overwrite one another's decision
(a withdrawal can never be silently reverted by a racing refresh).  On a
successful refresh ``index.json`` is written first, then the admission
state: a crash between the two leaves the admission state lagging the
index, never ahead of it, and the next refresh reconciles them.

Layout, under the catalogue store root (the existing catalogue cache
setting)::

    <root>/channels/<name>/index/<commit>/    the channel repo's tree
    <root>/channels/<name>/index.json         the recorded index commit (or,
                                              for an OCI or PyPI channel,
                                              the artifact digest served)
                                              and the accepted uri
    <root>/channels/<name>/admission.json     {step: {version: state}}
    <root>/channels/<name>/sources.json       {step: {repository, signer}}
    <root>/channels/<name>/reasons.json       withdrawal reasons, if any
    <root>/channels/<name>/held.json          held reasons, if any
    <root>/channels/<name>/gate.json          the gate that decided the state
    <root>/channels/<name>/offered/<commit>.json  the pinned offered versions
                                              of that index identity
    <root>/channels/<name>/releases/<sha256 of step/version>.json
                                              the verified release record,
                                              its signature and location
    <root>/channels/<name>/.lock              the per-channel state lock

A state file that does not exist means the empty state.  A state file that
exists but cannot be read or parsed, or holds the wrong shape, is an error:
:func:`ChannelCache.refresh`, approval, withdrawal and resolution of that
channel stop rather than decide on a state they could not read.  The
release records under ``releases/`` are the exception: they are verified
at each use, so an unreadable one is only skipped.

``sources.json`` records the repository and signer each step's admission
state was decided under.  When a later index moves a step to another
signer, the states stand and the next refresh re-verifies every admitted
version against the new signer, holding what does not verify.  When it
moves the step to another repository, every admitted version is held for
an approval, even when its release verifies from there; pending, rejected,
held and withdrawn states are kept whatever moves.

``index.json`` also records the uri the channel was accepted at.  When the
settings later name another uri for the same channel name, resolution
refuses until a refresh, and that refresh keeps the withdrawals but judges
every other version again.  ``gate.json`` records the gate that decided
the pending and rejected states; when the gate changes, the next refresh
judges those versions again with the new gate (admitted, held and
withdrawn versions are not changed by a gate change).

A verified release's record and signature are kept under ``releases/``, so
that resolving an admitted version needs no network.  They are verified again
at each use, against the index and keys then in force and the tree in the
store.  When a refresh can read no location of an admitted version, the
stored release keeps it admitted.

A ``range:`` index entry is resolved to a concrete version list once, at
refresh time, and pinned as server state under
``channels/<name>/offered/<commit>.json`` — *outside* the fetched index
tree, which no remote (a git mirror, an OCI registry, a package index)
supplies: an ``offered.json`` inside a fetched tree is ignored.  The
tags are listed through the ``channel_mirrors:`` rewrites like every
other fetch; a repository no location can list leaves its step out of
that refresh and is reported, never aborting it.  A later
refresh of the *same* commit keeps the pinned list (a new tag the
channel's range would match changes nothing until the channel publishes a
new index), and step resolution reads the list of the commit the space
accepted, never the step repository's live tags.

A step repo's verified trees land in the shared catalogue store, where step
resolution finds them.  A space's subscription state is kept next to that
space's own catalogue trees, under its store scope::

    <root>/space-<hash>/channels/<name>.json  the accepted index commit

The channel repo carries the public keys the channel vouches for, as
``keys/<fingerprint>.pem``: its own ``channel.yaml`` signers (which the
deployment's ``accepted_channels`` pins by fingerprint) and every
repository's step release signer (the ``signer`` fingerprint of the index's
``repositories`` entries).  A channel accepted without a pinned signer —
possible on a development server only — has its index verified against
whatever keys its repository carries instead.
"""

import fcntl
import hashlib
import json
import os
import re
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Tuple

from gbcommon.catalogue.channel import (
    ChannelError,
    ChannelIndex,
    ChannelRepository,
    ChannelStep,
    VersionRange,
    load_channel_index,
    verify_channel_index,
)
from gbcommon.catalogue.signing import (
    SignatureError,
    public_key_fingerprint,
)
from gbcommon.catalogue.source import same_source
from gbcommon.catalogue.steprelease import (
    ReleaseError,
    StepReleaseRecord,
    parse_tag,
)
from gbserver.catalogue.channel_fetch import (
    ChannelIndexFetchError,
    FetchedStepRelease,
    StepReleaseFetchError,
    StoredStepRelease,
    fetch_channel_index,
    fetch_step_release,
    verify_stored_release,
)
from gbserver.catalogue.channels_config import (
    AcceptedChannel,
    ChannelGate,
    ChannelMirror,
    SpaceChannel,
    accepted_channels_with_project,
    admit_decision,
    channel_mirrors,
    mirror_candidates,
)
from gbserver.catalogue.semver_range import parse_version
from gbserver.catalogue.settings import catalogue_settings
from gbserver.catalogue.step_sources import is_development_deployment
from gbserver.catalogue.store import (
    CatalogueStore,
    FetchError,
    fetch_uri,
    list_git_tags,
    space_scope,
)
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: The states a version may be in, in ``admission.json``.
ADMITTED = "admitted"
PENDING = "pending"
REJECTED = "rejected"
WITHDRAWN = "withdrawn"
HELD = "held"

#: The file, under ``channels/<name>/offered/<commit>.json``, that pins the
#: versions a ``range:`` entry was resolved to at the refresh of that index
#: identity.  It is server state, kept outside the fetched index tree: the
#: same file name inside a fetched tree is ignored (and never packaged).
_OFFERED_FILE = "offered.json"

#: A canonical ``MAJOR.MINOR.PATCH`` version: no leading zeros, so a version
#: has exactly one spelling and no ``01.2.3`` alias of ``1.2.3`` can exist.
_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")

#: The schedules :func:`due` understands without a cron library.
_SCHEDULES = {
    "@hourly": timedelta(hours=1),
    "@daily": timedelta(days=1),
    "@weekly": timedelta(weeks=1),
}

#: What an operator does about a damaged state file.
_REPAIR = (
    "restore the file from a backup, or delete it and refresh the channel; "
    "deleting it loses the approvals and withdrawals it held"
)


#: The reason of a version held because the index stopped listing its step.  A
#: refresh takes the hold back when the index lists the step again.
_UNLISTED = "the refreshed index no longer distributes the step from any repository"


class ChannelCacheError(RuntimeError):
    """Raised when a channel cannot be refreshed or its state changed."""


@dataclass(frozen=True)
class RefreshResult:
    """What a successful channel refresh did.

    Attributes:
        channel: The channel's name.
        index_commit: The index commit now cached.
        previous_commit: The previously cached index commit ("" when this
            was the first refresh).
        versions: The channel's whole admission state after the refresh,
            ``{step: {version: state}}``.
        held: The versions the refresh left ``held`` — admitted versions
            whose release record no longer verified — with the reason
            each was held for, ``{step: {version: reason}}``.
        skipped: The offered versions the gate could not judge, because no
            release that verifies could be read, with the reason,
            ``{step: {version: reason}}``.  The next refresh tries again.
    """

    channel: str
    index_commit: str
    previous_commit: str
    versions: Mapping[str, Mapping[str, str]]
    held: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    skipped: Mapping[str, Mapping[str, str]] = field(default_factory=dict)


def due(
    subscription: SpaceChannel,
    last_update: Optional[datetime],
    now: datetime,
) -> bool:
    """Whether ``subscription`` is due for a refresh at ``now``.

    A subscription without a ``schedule`` is always due.  A scheduled one is
    due when at least its interval passed since ``last_update`` (None means
    never updated, so due).  Without a cron library only the
    ``@hourly``/``@daily``/``@weekly`` names are understood; anything else
    is refused rather than silently never (or always) running.

    Args:
        subscription: The space's subscription.
        last_update: When the space last accepted an index of the channel;
            None when it never did.
        now: The current time.

    Returns:
        Whether the channel should be refreshed for the space.

    Raises:
        ChannelCacheError: If the schedule is not one of the supported
            names.
    """
    schedule = (subscription.schedule or "").strip()
    if not schedule:
        return True
    if schedule not in _SCHEDULES:
        raise ChannelCacheError(
            f"unsupported schedule {schedule!r} for channel "
            f"{subscription.name!r}: without croniter only "
            f"{', '.join(sorted(_SCHEDULES))} are understood"
        )
    if last_update is None:
        return True
    return now - last_update >= _SCHEDULES[schedule]


class ChannelCache:
    """The cached indexes of the accepted channels, and their admission state."""

    def __init__(self, root: Path) -> None:
        """Create the cache at ``root`` (the catalogue store root)."""
        self.root = Path(root)
        self._store = CatalogueStore(self.root)

    @classmethod
    def from_settings(cls) -> "ChannelCache":
        """The cache of the server's settings (store root, ``channels/`` under it)."""
        configured = catalogue_settings().catalogue_store_dir
        if configured:
            return cls(Path(configured))
        data_dir = os.environ.get("GBSERVER_DATA_DIR") or str(Path.home() / ".gbserver")
        return cls(Path(data_dir) / "catalogues")

    # ── paths ────────────────────────────────────────────────────────────

    def _channel_dir(self, name: str) -> Path:
        return self.root / "channels" / name

    def _index_tree(self, name: str, commit: str) -> Path:
        return self._channel_dir(name) / "index" / commit

    def _carried_path(self, name: str, commit: str) -> Path:
        return self._channel_dir(name) / "offered" / f"{commit}.carried.json"

    def _offered_path(self, name: str, commit: str) -> Path:
        """The server-state file pinning the offered versions of ``commit``."""
        return self._channel_dir(name) / "offered" / f"{commit}.json"

    @contextmanager
    def _channel_lock(self, name: str) -> Iterator[None]:
        """Hold the channel's exclusive state lock (refresh, approve, withdraw).

        Every read-modify-write of a channel's ``index.json`` /
        ``admission.json`` / ``sources.json`` runs under this lock, so two
        concurrent API calls (a refresh and a withdrawal, say) cannot each
        write a stale copy of the state and silently undo the other's
        decision.  The lock is a file lock: it serialises callers of one
        server and of several sharing the store.
        """
        path = self._channel_dir(name) / ".lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    # ── reading state ────────────────────────────────────────────────────

    def _read_state(self, name: str, filename: str) -> Optional[object]:
        """Parse a channel state file; None when it does not exist.

        Args:
            name: The channel's name, for the error message.
            filename: The file under the channel's directory.

        Returns:
            The parsed JSON value, or None when the file is missing (a
            missing state file means the empty state).

        Raises:
            ChannelCacheError: If the file exists but cannot be read or
                parsed, naming the file: the channel's refresh, approval,
                withdrawal and resolution stop rather than decide on a
                state they could not read.
        """
        path = self._channel_dir(name) / filename
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise ChannelCacheError(
                f"channel {name!r}: cannot read the state file {path}: "
                f"{exc}; {_REPAIR}"
            ) from exc

    @staticmethod
    def _state_error(name: str, path: Path) -> ChannelCacheError:
        """The error for a state file whose contents hold the wrong shape."""
        return ChannelCacheError(
            f"channel {name!r}: the state file {path} does not hold the "
            f"shape this server wrote; {_REPAIR}"
        )

    def _index_state(self, name: str) -> Tuple[str, str]:
        """The channel's cached ``(index commit, accepted uri)``.

        Raises:
            ChannelCacheError: If ``index.json`` exists but cannot be read,
                parsed or shaped.
        """
        path = self._channel_dir(name) / "index.json"
        data = self._read_state(name, "index.json")
        if data is None:
            return "", ""
        if not isinstance(data, dict) or not isinstance(data.get("index_commit"), str):
            raise self._state_error(name, path)
        uri = data.get("uri", "")
        if not isinstance(uri, str):
            raise self._state_error(name, path)
        return data["index_commit"], uri

    def index_commit(self, name: str) -> str:
        """The channel's cached index commit, "" when it was never refreshed."""
        return self._index_state(name)[0]

    def index_uri(self, name: str) -> str:
        """The uri the channel was accepted at, "" when never refreshed.

        Written beside the cached index commit, so a channel re-accepted
        under the same name at another uri is told apart from the one the
        state belongs to.
        """
        return self._index_state(name)[1]

    def cached_index(self, name: str) -> Optional[ChannelIndex]:
        """The channel's cached index, None when it was never refreshed."""
        commit = self.index_commit(name)
        if not commit:
            return None
        tree = self._index_tree(name, commit)
        if not tree.is_dir():
            return None
        try:
            return load_channel_index(tree)
        except ChannelError:
            return None

    def index_tree(self, name: str, commit: str) -> Path:
        """The channel repo's tree directory of ``commit``.

        The tree a :func:`refresh` of ``commit`` fetched; a caller reads the
        index of a commit a space accepted, or the keys the repo carries,
        from it.  The directory may not exist (a commit never fetched).
        """
        return self._index_tree(name, commit)

    def pinned_offered(self, name: str, commit: str) -> Dict[str, List[str]]:
        """The offered versions pinned for one cached index identity.

        Reads the server state a refresh of ``commit`` recorded (never a
        file inside the fetched tree): the concrete version list every
        ``range:`` entry of that index was resolved to, so a lookup reads
        what that index offers, not the step repository's live tags.

        Args:
            name: The channel's name.
            commit: The index identity (a git commit, or an OCI or PyPI
                artifact digest).

        Returns:
            The pinned lists, ``{step: [version, ...]}``, ascending; empty
            when the identity was never refreshed.
        """
        return pinned_offered_versions(self._offered_path(name, commit))

    def admission(self, name: str) -> Dict[str, Dict[str, str]]:
        """The channel's admission state, ``{step: {version: state}}``.

        Raises:
            ChannelCacheError: If ``admission.json`` exists but cannot be
                read, parsed or shaped.
        """
        path = self._channel_dir(name) / "admission.json"
        data = self._read_state(name, "admission.json")
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise self._state_error(name, path)
        states: Dict[str, Dict[str, str]] = {}
        for step, versions in data.items():
            if not isinstance(step, str) or not isinstance(versions, dict):
                raise self._state_error(name, path)
            for version, state in versions.items():
                if not _VERSION_RE.fullmatch(version) or not isinstance(state, str):
                    raise self._state_error(name, path)
            states[step] = dict(versions)
        return states

    def sources(self, name: str) -> Dict[str, Dict[str, str]]:
        """The repository and signer each step's admission state was decided under.

        ``{step: {"repository": uri, "signer": fingerprint}}``, read from the
        channel's ``sources.json`` (empty when the channel was never
        refreshed).

        Raises:
            ChannelCacheError: If ``sources.json`` exists but cannot be
                read, parsed or shaped.
        """
        path = self._channel_dir(name) / "sources.json"
        data = self._read_state(name, "sources.json")
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise self._state_error(name, path)
        sources: Dict[str, Dict[str, str]] = {}
        for step, entry in data.items():
            if not isinstance(step, str) or not isinstance(entry, dict):
                raise self._state_error(name, path)
            repository = entry.get("repository")
            signer = entry.get("signer")
            if not isinstance(repository, str) or not isinstance(signer, str):
                raise self._state_error(name, path)
            sources[step] = {"repository": repository, "signer": signer}
        return sources

    def status(self, name: str) -> Dict[str, object]:
        """The channel's cached index commit, admission state and held reasons."""
        return {
            "channel": name,
            "index_commit": self.index_commit(name),
            "versions": self.admission(name),
            "held": self.held_reasons(name),
        }

    def reasons(self, name: str) -> Dict[str, str]:
        """The channel's withdrawal reasons, ``{"step/version": reason}``.

        Raises:
            ChannelCacheError: If ``reasons.json`` exists but cannot be
                read, parsed or shaped.
        """
        path = self._channel_dir(name) / "reasons.json"
        data = self._read_state(name, "reasons.json")
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise self._state_error(name, path)
        for key, value in data.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise self._state_error(name, path)
        return dict(data)

    def held_reasons(self, name: str) -> Dict[str, Dict[str, str]]:
        """The reasons the channel's versions are held, ``{step: {version: reason}}``.

        Read from the channel's ``held.json`` (empty when the channel was
        never refreshed or holds nothing): the reason each admitted version
        was held for when its release record stopped verifying.  A version
        no longer held (relocated to another source, or approved after a
        re-verification) leaves no entry behind.

        Raises:
            ChannelCacheError: If ``held.json`` exists but cannot be read,
                parsed or shaped.
        """
        path = self._channel_dir(name) / "held.json"
        data = self._read_state(name, "held.json")
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise self._state_error(name, path)
        held: Dict[str, Dict[str, str]] = {}
        for step, versions in data.items():
            if not isinstance(step, str) or not isinstance(versions, dict):
                raise self._state_error(name, path)
            for version, reason in versions.items():
                if not isinstance(version, str) or not isinstance(reason, str):
                    raise self._state_error(name, path)
            held[step] = dict(versions)
        return held

    # ── the gate the state was decided under ─────────────────────────────

    def _gate_state(self, name: str) -> Optional[bytes]:
        """The gate that decided the channel's state, None when none is stored.

        ``gate.json`` is read tolerantly: a missing or unreadable file is
        read as no gate recorded, so the next refresh judges every pending
        and rejected version again rather than stop.
        """
        try:
            return (self._channel_dir(name) / "gate.json").read_bytes()
        except OSError:
            return None

    # ── verified releases ────────────────────────────────────────────────

    def _release_path(self, name: str, step: str, version: str) -> Path:
        key = hashlib.sha256(f"{step}/{version}".encode("utf-8")).hexdigest()
        return self._channel_dir(name) / "releases" / f"{key}.json"

    def stored_release(
        self, name: str, step: str, version: str
    ) -> Optional[StoredStepRelease]:
        """The release of a version as the server last verified it.

        The caller verifies it again with
        :func:`~gbserver.catalogue.channel_fetch.verify_stored_release`
        before using it.  None when nothing readable is stored: the version
        was never verified, or a server without this file verified it.
        """
        try:
            data = json.loads(
                self._release_path(name, step, version).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        fields = [data.get(key) for key in ("record", "signature", "location")]
        if not all(isinstance(value, str) for value in fields):
            return None
        record, signature, location = fields
        try:
            return StoredStepRelease(
                record_json=record.encode("utf-8"),
                signature=signature,
                location=location,
            )
        except UnicodeEncodeError:
            return None

    def _store_release(
        self, name: str, step: str, version: str, fetched: FetchedStepRelease
    ) -> None:
        """Keep a verified release, so that resolution needs no network."""
        _atomic_write(
            self._release_path(name, step, version),
            _json_bytes(
                {
                    "step": step,
                    "version": version,
                    "record": fetched.record_json.decode("utf-8"),
                    "signature": fetched.signature,
                    "location": fetched.location,
                }
            ),
        )

    # ── space subscription state ─────────────────────────────────────────

    def _space_state_path(self, space: str, channel: str) -> Path:
        return self.root / space_scope(space) / "channels" / f"{channel}.json"

    def space_state(self, space: str, channel: str) -> Dict[str, str]:
        """The space's subscription state of ``channel``.

        ``accepted_index_commit`` is "" when the space accepted no index of
        the channel yet; ``updated_at`` is the ISO timestamp of the last
        update ("" when never).
        """
        try:
            data = json.loads(
                self._space_state_path(space, channel).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return {"accepted_index_commit": "", "updated_at": ""}
        if not isinstance(data, dict):
            return {"accepted_index_commit": "", "updated_at": ""}
        return {
            "accepted_index_commit": str(data.get("accepted_index_commit") or ""),
            "updated_at": str(data.get("updated_at") or ""),
        }

    def space_commit(self, space: str, channel: str) -> str:
        """The index commit the space accepted for ``channel`` ("" for none)."""
        return self.space_state(space, channel)["accepted_index_commit"]

    def update_space(self, space: str, channel: str) -> str:
        """Move the space's accepted index of ``channel`` to the cached commit.

        Only called after a successful :meth:`refresh`: a failed refresh
        leaves both the cache and the space's accepted commit untouched.

        Args:
            space: The space's name.
            channel: The channel's name.

        Returns:
            The index commit the space now accepts.

        Raises:
            ChannelCacheError: If the channel was never refreshed.
        """
        commit = self.index_commit(channel)
        if not commit:
            raise ChannelCacheError(
                f"channel {channel!r} was never refreshed; refresh it before "
                f"updating space {space!r}"
            )
        state = {
            "accepted_index_commit": commit,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        path = self._space_state_path(space, channel)
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, _json_bytes(state))
        return commit

    # ── refresh ──────────────────────────────────────────────────────────

    def refresh(
        self,
        accepted: AcceptedChannel,
        all_accepted: Optional[List[AcceptedChannel]] = None,
    ) -> RefreshResult:
        """Refresh a channel: fetch, verify, check overlaps, admit versions.

        The channel's current index is fetched from its accepted location —
        a git repository's tip, or the OCI artifact or PyPI wheel its signed
        index is published to, with the ``channel_mirrors:`` rewrites tried
        first — its ``channel.yaml`` verified against the accepted key
        fingerprints, and the index checked against every other accepted
        channel's cached index: a repository URI or channel name claimed by
        two accepted channels is refused.  Only then is the index recorded
        and every new step version run through the channel's gate.  Every
        admitted version's release record is also re-verified against the
        keys the freshly verified index trusts: one that no longer verifies
        is moved to the ``held`` state, its reason recorded, and the refresh
        reports it (a held version stays held until an approval re-verifies
        it; refresh never restores one).  The
        offered versions of a ``range:`` entry are resolved against the step
        repository's tags here, once — through the ``channel_mirrors:``
        rewrites, like every other fetch — and pinned as server state keyed
        by this index identity (``channels/<name>/offered/<commit>.json``, a
        file a fetched tree cannot supply): a re-refresh of the same commit
        keeps the pinned list.  A repository whose tags no location can
        list leaves that step out of this refresh (a previously pinned
        list for the unchanged commit is kept) and is reported, like a
        release that cannot be fetched, rather than aborting the refresh.
        A step the index moves to another signer keeps its states, and the
        re-verification holds what does not verify under the new signer; a
        step the index moves to another repository has every admitted
        version held for an approval, even when its release verifies from
        there.  A version the refreshed index no longer lists, through its
        repository or its step, is held with a reason.  When the settings
        name another uri for the channel's name than the one its state was
        accepted at, the refresh keeps the withdrawals and judges every
        other version again, as if the channel was never refreshed.  When
        the gate changed since the state was decided, pending and rejected
        versions are judged again with the new gate.  Any failure before
        the state is written keeps the previous cached index, admission
        state and commit.

        Args:
            accepted: The accepted channel to refresh.
            all_accepted: Every accepted channel of the deployment, for the
                overlap check; the setting's when None.

        Returns:
            What the refresh did.

        Raises:
            ChannelCacheError: If the index cannot be fetched, the index does
                not verify or names another channel, another accepted
                channel claims a repository or the name, a repository's
                signer key is missing from the channel repo, or the cached
                index kept changing while the refresh ran (it starts again
                at most three times).
        """
        if all_accepted is None:
            all_accepted = accepted_channels_with_project()
        mirrors = channel_mirrors()
        attempts = 0
        while True:
            attempts += 1
            # The cached commit is read before the fetch: under the lock
            # below, a commit that changed meanwhile means another refresh
            # landed a newer index while this one was fetching, and this
            # refresh starts again rather than roll it back.
            before = self.index_commit(accepted.name)
            try:
                fetched = fetch_channel_index(
                    accepted.name,
                    accepted.uri,
                    self._channel_dir(accepted.name) / "index",
                    mirrors,
                )
            except ChannelIndexFetchError as exc:
                raise ChannelCacheError(
                    f"channel {accepted.name!r}: cannot fetch {accepted.uri}: {exc}"
                ) from exc
            commit = fetched.identity
            tree = fetched.tree
            try:
                index = load_channel_index(tree)
            except ChannelError as exc:
                raise ChannelCacheError(
                    f"channel {accepted.name!r}: cannot parse the index at "
                    f"{commit}: {exc}"
                ) from exc
            if index.channel != accepted.name:
                raise ChannelCacheError(
                    f"channel {accepted.name!r}: the index at {commit} names "
                    f"channel {index.channel!r}"
                )
            self._verify_index(tree, index, accepted)
            self._check_overlap(accepted, index, all_accepted)
            # The offered versions of every step, resolved before the lock (a
            # ``range:`` entry lists the step repository's tags, a network read)
            # and pinned to this index identity as server state: a re-refresh of
            # the same commit keeps the list it was first resolved to.
            offered, carried = self._pinned_offered(accepted, index, commit, mirrors)
            # The fetches and checks are done; the state change runs under the
            # channel's lock, so it cannot interleave with an approval or a
            # withdrawal and overwrite it with a stale copy.
            with self._channel_lock(accepted.name):
                previous, previous_uri = self._index_state(accepted.name)
                if previous != before:
                    # Another refresh landed a different index while this
                    # one fetched: start again from the new cached commit,
                    # so an older index is never written back over a newer
                    # one.  The refresh runs at most three times.
                    if attempts >= 3:
                        raise ChannelCacheError(
                            f"channel {accepted.name!r}: the cached index "
                            f"changed {attempts} times while the refresh "
                            "ran; run the refresh again"
                        )
                    continue
                admission = self.admission(accepted.name)
                sources = self.sources(accepted.name)
                held = self.held_reasons(accepted.name)
                if previous_uri and not _same_uri(previous_uri, accepted.uri):
                    # The channel was re-accepted under the same name at
                    # another uri: the state belongs to a channel the
                    # deployment no longer accepts.  Keep the withdrawals,
                    # judge every other version again.
                    admission = {
                        step: {
                            version: state
                            for version, state in versions.items()
                            if state == WITHDRAWN
                        }
                        for step, versions in admission.items()
                    }
                    admission = {
                        step: versions
                        for step, versions in admission.items()
                        if versions
                    }
                    sources = {}
                    held = {}
                    # Written before the index of the new uri: a crash in
                    # between must not leave the new channel with versions
                    # that were admitted from the old one.
                    _atomic_write(
                        self._channel_dir(accepted.name) / "admission.json",
                        _json_bytes(admission),
                    )
                gate_now = _gate_json(accepted.gate)
                gate_changed = self._gate_state(accepted.name) != gate_now
                self._relocate_steps(index, admission, sources, held)
                self._reverify_admitted(accepted, index, tree, admission, held)
                all_judged, skipped = self._admit(
                    accepted, index, tree, admission, offered, gate_changed
                )
                # A step the index offers but nothing was decided for (every
                # version withdrawn or unverifiable) leaves no empty entry behind.
                admission = {
                    step: states for step, states in admission.items() if states
                }
                # The held reasons track the held versions: a version no longer
                # held (relocated to another source, say) leaves no reason
                # behind.
                held = {
                    step: {
                        version: reason
                        for version, reason in versions.items()
                        if admission.get(step, {}).get(version) == HELD
                    }
                    for step, versions in held.items()
                }
                held = {step: versions for step, versions in held.items() if versions}
                channel_dir = self._channel_dir(accepted.name)
                channel_dir.mkdir(parents=True, exist_ok=True)
                # The index first, the state derived from it after: a crash
                # between the writes leaves the admission state lagging the
                # index, never ahead of it, and the next refresh reconciles.
                _atomic_write(
                    channel_dir / "index.json",
                    _json_bytes({"index_commit": commit, "uri": accepted.uri}),
                )
                _atomic_write(channel_dir / "admission.json", _json_bytes(admission))
                _atomic_write(channel_dir / "sources.json", _json_bytes(sources))
                _atomic_write(channel_dir / "held.json", _json_bytes(held))
                if all_judged:
                    _atomic_write(channel_dir / "gate.json", gate_now)
                _atomic_write(
                    self._offered_path(accepted.name, commit), _json_bytes(offered)
                )
                _atomic_write(
                    self._carried_path(accepted.name, commit), _json_bytes(carried)
                )
            for step, reason in carried.items():
                skipped.setdefault(step, {})["(new versions)"] = reason
            return RefreshResult(
                channel=accepted.name,
                index_commit=commit,
                previous_commit=previous,
                versions={step: dict(states) for step, states in admission.items()},
                held={step: dict(reasons) for step, reasons in held.items()},
                skipped=skipped,
            )

    def _verify_index(
        self, tree: Path, index: ChannelIndex, accepted: AcceptedChannel
    ) -> None:
        """Verify ``channel.yaml`` with an accepted key the repo carries.

        The channel repo carries its signers' public keys as
        ``keys/<fingerprint>.pem``; only a key whose fingerprint the
        deployment accepted may verify the index.  A channel accepted
        without a pinned signer — which only a development server allows —
        verifies against any key the repo carries instead: acceptance
        already warned, and the signature must still verify.
        """
        try:
            signature = (tree / "channel.yaml.sig").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise ChannelCacheError(
                f"channel {accepted.name!r}: cannot read the index signature: {exc}"
            ) from exc
        if not signature:
            raise ChannelCacheError(
                f"channel {accepted.name!r}: the index signature is empty"
            )
        pinned = accepted.keys
        carried = _carried_keys(tree)
        if pinned:
            candidates = [(pem, fp) for pem, fp in carried if fp in pinned]
        else:
            # No signer pinned: only a development server accepts such a
            # channel, and it trusts the keys the repo itself carries.
            candidates = carried if is_development_deployment() else []
        verified = False
        for pem, _fingerprint in candidates:
            try:
                verify_channel_index(index, signature, pem)
            except SignatureError:
                continue
            verified = True
            break
        if not verified:
            if pinned:
                raise ChannelCacheError(
                    f"channel {accepted.name!r}: no accepted key verified the "
                    f"index (accepted fingerprints: {', '.join(pinned)})"
                )
            raise ChannelCacheError(
                f"channel {accepted.name!r}: no key the channel repo carries "
                "verified the index; the deployment pins no signer for the "
                "channel, which only a development server accepts"
            )

    def _check_overlap(
        self,
        accepted: AcceptedChannel,
        index: ChannelIndex,
        all_accepted: List[AcceptedChannel],
    ) -> None:
        """Refuse a repository URI or channel name two accepted channels claim."""
        for other in all_accepted:
            if other.name == accepted.name:
                continue
            # A repository of the index may not be another channel's own
            # repo, and the channel's own repo may not be another channel's
            # repository, whatever either side has cached.
            for repository in index.repositories:
                if same_source(repository.uri, other.uri):
                    raise ChannelCacheError(
                        f"repository {repository.uri!r} is claimed by both "
                        f"{accepted.name!r} and {other.name!r}"
                    )
            other_index = self.cached_index(other.name)
            if other_index is None:
                continue
            if other_index.channel == index.channel:
                raise ChannelCacheError(
                    f"channel name {index.channel!r} is claimed by both "
                    f"{accepted.name!r} and {other.name!r}"
                )
            for other_repository in other_index.repositories:
                if same_source(accepted.uri, other_repository.uri):
                    raise ChannelCacheError(
                        f"repository {other_repository.uri!r} is claimed by both "
                        f"{accepted.name!r} and {other.name!r}"
                    )
                for repository in index.repositories:
                    if same_source(repository.uri, other_repository.uri):
                        raise ChannelCacheError(
                            f"repository {repository.uri!r} is claimed by both "
                            f"{accepted.name!r} and {other.name!r}"
                        )

    def _relocate_steps(
        self,
        index: ChannelIndex,
        admission: Dict[str, Dict[str, str]],
        sources: Dict[str, Dict[str, str]],
        held: Dict[str, Dict[str, str]],
    ) -> None:
        """Move a step's admission state when its repository or signer changes.

        No state is dropped: withdrawn, pending, rejected and held states
        stay whatever the index does.  When the index moves a step to
        another repository, every admitted version is held for an approval,
        even when its release verifies from there: the admission was
        decided against a source the channel no longer names.  When only
        the signer changes, the admitted states stand and
        :meth:`_reverify_admitted` re-verifies them against the new signer,
        holding what does not verify.

        Args:
            index: The freshly verified index.
            admission: The channel's admission state, mutated in place.
            sources: The recorded ``{step: source}`` mapping, updated in
                place to the sources this index distributes under.
            held: The recorded held reasons, updated in place with a reason
                per version the relocation holds.
        """
        for repository in index.repositories:
            for step_name in repository.steps:
                recorded = sources.get(step_name)
                if recorded is not None and not same_source(
                    recorded.get("repository", ""), repository.uri
                ):
                    reasons = held.get(step_name, {})
                    for version, state in admission.get(step_name, {}).items():
                        if state != ADMITTED and reasons.get(version) != _UNLISTED:
                            continue
                        reason = (
                            "the step moved to another repository "
                            f"({repository.uri}); approve it to admit it "
                            "from there"
                        )
                        admission[step_name][version] = HELD
                        held.setdefault(step_name, {})[version] = reason
                        logger.warning(
                            "channel %r: step %s %s is held: %s",
                            index.channel,
                            step_name,
                            version,
                            reason,
                        )
                sources[step_name] = {
                    "repository": repository.uri,
                    "signer": repository.signer,
                }

    def _pinned_offered(
        self,
        accepted: AcceptedChannel,
        index: ChannelIndex,
        commit: str,
        mirrors: List[ChannelMirror],
    ) -> Tuple[Dict[str, List[str]], Dict[str, str]]:
        """The offered versions of every step, pinned to the index ``commit``.

        The pinned lists are server state, keyed by the channel and the
        index identity and kept *outside* the fetched tree: a list a refresh
        of the same commit already pinned (a re-refresh) wins, so a
        ``range:`` entry is resolved against the step repository's tags
        once, at the first refresh of the commit it belongs to, and a tag
        pushed later changes nothing until the channel publishes a new
        index.  An ``offered.json`` inside the fetched tree is ignored —
        the remote (a git mirror, an OCI registry, a package index) never
        supplies this state.  A step no pinned list covers (a step the
        index added) is resolved live, through the mirror rules like every
        other fetch; an exact ``versions`` list never touches the step
        repository.  When no location can list a repository's tags, its step
        keeps the versions the previous index offered, as far as the new
        entry's range has them, and the next refresh lists the tags again.
        The other steps of the channel are not affected.

        Args:
            accepted: The accepted channel being refreshed.
            index: The freshly verified index.
            commit: The index identity the refresh fetched (a git commit,
                or the artifact digest of an OCI or PyPI channel).
            mirrors: The deployment's mirror rules.

        Returns:
            ``{step: [version, ...]}``, ascending, for every step the index
            distributes whose offered versions are known, and the steps whose
            tags could not be listed, with the reason.
        """
        name = accepted.name
        pinned = pinned_offered_versions(self._offered_path(name, commit))
        previous = self.cached_index(name)
        previous_offered = self.pinned_offered(name, self.index_commit(name))
        retry = self._read_carried(name, commit)
        offered: Dict[str, List[str]] = {}
        carried: Dict[str, str] = {}
        for repository in index.repositories:
            for step_name, step in sorted(repository.steps.items()):
                if step_name in pinned and step_name not in retry:
                    offered[step_name] = pinned[step_name]
                elif step_name not in offered:
                    versions = _offered_versions(
                        repository.uri, step_name, step, mirrors
                    )
                    if versions is not None:
                        offered[step_name] = versions
                        continue
                    carried[step_name] = (
                        f"the tags of {repository.uri} cannot be listed; the "
                        "versions known before are kept"
                    )
                    try:
                        source = previous.step(step_name)[0] if previous else None
                    except KeyError:
                        source = None
                    if source and same_source(source.uri, repository.uri):
                        offered[step_name] = [
                            version
                            for version in previous_offered.get(step_name, [])
                            if VersionRange(step.range).matches(version)
                        ]
        return offered, carried

    def _read_carried(self, name: str, commit: str) -> List[str]:
        """The steps whose pinned versions were carried from an older index."""
        try:
            data = json.loads(self._carried_path(name, commit).read_text("utf-8"))
        except (OSError, ValueError):
            return []
        return list(data) if isinstance(data, dict) else []

    def _admit(
        self,
        accepted: AcceptedChannel,
        index: ChannelIndex,
        tree: Path,
        admission: Dict[str, Dict[str, str]],
        offered: Mapping[str, List[str]],
        gate_changed: bool = False,
    ) -> Tuple[bool, Dict[str, Dict[str, str]]]:
        """Run the gate over every version the index offers, in order.

        Every version in an index entry's ``withdrawn`` list becomes
        withdrawn, whether or not the entry still offers it (a maintainer
        may move a version from ``versions:`` to ``withdrawn:``, or delete
        its tag so a range no longer resolves it).  A version already in
        the admission state keeps its state (pending stays pending until
        approved, held stays held until an approval re-verifies it), unless
        the gate changed since the state was decided: pending and rejected
        versions are then judged again with the new gate, while admitted,
        held and withdrawn ones are not changed by a gate change.  A new
        version is verified against its step release record first: one that
        cannot be fetched or verified is left out, to be retried on the
        next refresh.

        Args:
            accepted: The accepted channel the gate belongs to.
            index: The freshly verified index.
            tree: The index tree, carrying the signer keys.
            admission: The channel's admission state, mutated in place.
            offered: The pinned offered versions per step, from
                :meth:`_pinned_offered`.
            gate_changed: Whether the gate differs from the one the state
                was decided under.

        Returns:
            Whether the gate in force has judged every pending and rejected
            version, and the versions left out with the reason,
            ``{step: {version: reason}}``.  When a release did not verify,
            the next refresh judges its version again.
        """
        all_judged = True
        skipped: Dict[str, Dict[str, str]] = {}
        keys = {fingerprint: pem for pem, fingerprint in _carried_keys(tree)}
        for repository in index.repositories:
            for step_name, step in sorted(repository.steps.items()):
                states = admission.setdefault(step_name, {})
                for version in step.withdrawn:
                    if states.get(version) != WITHDRAWN:
                        states[version] = WITHDRAWN
                for version in offered.get(step_name, []):
                    current = states.get(version)
                    if current == WITHDRAWN:
                        continue
                    if version in step.withdrawn:
                        states[version] = WITHDRAWN
                        continue
                    if current in (ADMITTED, HELD):
                        continue
                    if current in (PENDING, REJECTED) and not gate_changed:
                        continue
                    # Verify, and store, the release before the gate decides
                    # it; one that does not verify keeps the state it has.
                    reason = self._verify_step_release(
                        accepted, repository, step_name, version, keys
                    )
                    if reason is not None:
                        skipped.setdefault(step_name, {})[version] = reason
                        all_judged = all_judged and current is None
                        continue
                    decision = admit_decision(
                        accepted.gate,
                        version,
                        [v for v, s in states.items() if s == ADMITTED],
                    )
                    states[version] = {
                        "admit": ADMITTED,
                        "pending": PENDING,
                        "reject": REJECTED,
                    }[decision]
        return all_judged, skipped

    def _reverify_admitted(
        self,
        accepted: AcceptedChannel,
        index: ChannelIndex,
        tree: Path,
        admission: Dict[str, Dict[str, str]],
        held: Dict[str, Dict[str, str]],
    ) -> None:
        """Re-verify every admitted version's release record, in place.

        Trust changes: the freshly verified index may carry new keys, a
        repository's record may have been rewritten, a signer rotated.  On
        every refresh each admitted version's release record is fetched and
        verified again, against the repository and signer the *current*
        index names and the keys its tree carries; one that no longer
        verifies moves to the ``held`` state with its reason recorded in
        ``held`` — not admitted (no resolution serves it), not withdrawn
        (an approval that re-verifies it brings it back).  A version already
        held is left alone: only an approval re-verifies it, except one held
        because its step was not listed, which is verified and admitted again
        when the same repository lists the step again.  A step the
        refreshed index no longer lists, through its repository or its step
        entry, has its admitted versions held with a reason: a version the
        channel stopped distributing is not served on the strength of the
        index that still listed it.

        When no location can be read at all, a version whose stored release
        still verifies against the current index and keys stays admitted, so
        an outage of a step repository does not stop its users.  A location
        that serves another release under an admitted version's number has
        that version held, and the stored release is kept.

        Args:
            accepted: The accepted channel being refreshed.
            index: The freshly verified index.
            tree: The index tree, carrying the signer keys.
            admission: The channel's admission state, mutated in place.
            held: The recorded held reasons, ``{step: {version: reason}}``,
                updated in place with a fresh reason per newly held
                version.
        """
        keys = {fingerprint: pem for pem, fingerprint in _carried_keys(tree)}
        for step_name in sorted(admission):
            states = admission[step_name]
            try:
                repository, _entry = index.step(step_name)
            except KeyError:
                # The refreshed index no longer lists the step, because its
                # repository or its step entry is gone.
                for version in sorted(states, key=parse_version):
                    if states.get(version) != ADMITTED:
                        continue
                    reason = _UNLISTED
                    states[version] = HELD
                    held.setdefault(step_name, {})[version] = reason
                    logger.warning(
                        "channel %r: step %s %s is held: %s",
                        accepted.name,
                        step_name,
                        version,
                        reason,
                    )
                continue
            for version in sorted(states, key=parse_version):
                relisted = (
                    states.get(version) == HELD
                    and held.get(step_name, {}).get(version) == _UNLISTED
                )
                if states.get(version) != ADMITTED and not relisted:
                    continue
                try:
                    reason = self._verify_step_release(
                        accepted,
                        repository,
                        step_name,
                        version,
                        keys,
                        admitted=True,
                    )
                except ChannelCacheError as exc:
                    # The index names a signer whose key the channel
                    # repo no longer carries: the version cannot be
                    # verified against the currently trusted keys.
                    reason = str(exc)
                if reason is None:
                    states[version] = ADMITTED
                    continue
                states[version] = HELD
                held.setdefault(step_name, {})[version] = reason
                logger.warning(
                    "channel %r: step %s %s is held: %s",
                    accepted.name,
                    step_name,
                    version,
                    reason,
                )

    def _verify_step_release(
        self,
        accepted: AcceptedChannel,
        repository: ChannelRepository,
        step: str,
        version: str,
        keys: Dict[str, bytes],
        admitted: bool = False,
    ) -> Optional[str]:
        """Fetch and verify the step release of one version, and store it.

        The release is fetched from the repository's records location (the
        repository itself by default) or, when git cannot be reached, from
        the distributions the channel index lists for the repository, in
        order — every copy verified the same way, with the repository's
        signer key (carried by the channel repo) and the tree's content
        hash against the record.  The record must name exactly the
        ``(step, version, repository)`` being admitted — the fetched slot
        and the signed record must agree — and the tree lands in the shared
        catalogue store, where step resolution finds it.  The verified
        record and signature are stored beside the admission state, so that
        a build resolves the version without fetching it again.

        Args:
            accepted: The accepted channel.
            repository: The repository the index distributes the step from.
            step: The step's name.
            version: The version.
            keys: The signer keys the channel repo carries, by fingerprint.
            admitted: Whether the version is admitted already.  Its stored
                release then stands when no location can be read, and a
                different release under the same version is refused.

        Returns:
            None when the release verified; the reason it did not when it
            failed.  A failure is logged, never raised, so one broken
            release does not block the channel.

        Raises:
            ChannelCacheError: If the channel repo carries no key for the
                repository's signer, so no record of the repository can
                ever verify.
        """
        where = f"channel {accepted.name!r}: step {step} {version}"
        pem = keys.get(repository.signer)
        if pem is None:
            raise ChannelCacheError(
                f"{where}: the channel repo carries no key for the "
                f"repository's signer {repository.signer!r}"
            )
        stored = self.stored_release(accepted.name, step, version) if admitted else None
        try:
            fetched = fetch_step_release(
                repository,
                accepted.name,
                step,
                version,
                pem,
                self._store,
            )
        except Exception as exc:  # noqa: BLE001 - logged, retried next refresh
            if (
                stored is not None
                and isinstance(exc, StepReleaseFetchError)
                and not exc.refused
                and self._stored_verifies(stored, repository, step, version, pem)
            ):
                logger.warning(
                    "%s: no location can be read, the version stays admitted "
                    "on its stored release: %s",
                    where,
                    exc,
                )
                return None
            logger.warning("%s: the release does not verify: %s", where, exc)
            return f"the release does not verify: {exc}"
        if stored is not None and stored.record_json != fetched.record_json:
            changed = self._changed_release(stored, fetched.record)
            logger.warning("%s: %s", where, changed)
            return changed
        self._store_release(accepted.name, step, version, fetched)
        return None

    def _stored_verifies(
        self,
        stored: StoredStepRelease,
        repository: ChannelRepository,
        step: str,
        version: str,
        pem: bytes,
    ) -> bool:
        """Whether a stored release stands against ``repository`` and ``pem``.

        A record that verifies but whose tree the store lost stands too: a
        build fetches the tree again, and verifies it, before it runs.
        """
        try:
            verify_stored_release(stored, repository, step, version, pem, self._store)
        except (ReleaseError, SignatureError):
            return False
        except (FetchError, OSError):
            return True
        return True

    @staticmethod
    def _changed_release(stored: StoredStepRelease, record: StepReleaseRecord) -> str:
        """The reason a version is held when its release was replaced."""
        try:
            before = StepReleaseRecord.from_json(stored.record_json)
            was = f"commit {before.commit}, content hash {before.content_hash}"
        except ReleaseError:
            was = "an unreadable stored record"
        return (
            "the release was replaced after it was admitted: it was "
            f"{was}; it is now commit {record.commit}, content hash "
            f"{record.content_hash}"
        )

    # ── approve / withdraw ───────────────────────────────────────────────

    def approve(self, accepted: AcceptedChannel, step: str, version: str) -> str:
        """Approve a pending (or rejected, or held) version of a step.

        The version is verified first, against the cached index and the keys
        it carries: the index may have changed since a waiting version was
        verified, and an approval is the only way back from ``held``.  It
        refuses while the release does not verify, with the reason.  A held
        version's reason is cleared when it is admitted.

        Args:
            accepted: The accepted channel the version belongs to.
            step: The step's name.
            version: The version.

        Returns:
            The version's new state ("admitted").

        Raises:
            ChannelCacheError: If the channel was never refreshed, the
                version is not spelled canonically, the step or version is
                not one the channel offered, the step is one the channel's
                cached index no longer distributes (an approval is refused
                while the index does not list it), the version was withdrawn
                (a withdrawn version never comes back), or its release does
                not verify.
        """
        channel = accepted.name
        _check_version(version)
        with self._channel_lock(channel):
            admission, states = self._step_states(channel, step)
            index = self.cached_index(channel)
            if index is not None:
                try:
                    index.step(step)
                except KeyError:
                    raise ChannelCacheError(
                        f"cannot approve {step} {version} of channel "
                        f"{channel!r}: the channel's index no longer "
                        "distributes the step"
                    )
            current = states.get(version)
            if current is None:
                if self._is_offered(channel, step, version):
                    raise ChannelCacheError(
                        f"cannot approve {step} {version} of channel "
                        f"{channel!r}: no refresh has read a release of it that "
                        "verifies; run gb channel refresh to see the reason"
                    )
                raise ChannelCacheError(
                    f"channel {channel!r} offers no {step} {version}"
                )
            if current == WITHDRAWN:
                raise ChannelCacheError(
                    f"cannot approve {step} {version}: a withdrawn version "
                    "never comes back"
                )
            if current != ADMITTED:
                # The index may name another repository or signer than the
                # one a waiting version was verified against.
                reason = self._reverify(accepted, channel, step, version)
                if reason is not None:
                    raise ChannelCacheError(
                        f"cannot approve {step} {version} of channel "
                        f"{channel!r}: it is {current} and does not verify "
                        f"({reason})"
                    )
            if current == HELD:
                held = self.held_reasons(channel)
                if step in held:
                    held[step].pop(version, None)
                held = {name: reasons for name, reasons in held.items() if reasons}
                _atomic_write(
                    self._channel_dir(channel) / "held.json", _json_bytes(held)
                )
            if current != ADMITTED:
                states[version] = ADMITTED
                self._write_admission(channel, admission)
        return ADMITTED

    def _reverify(
        self, accepted: AcceptedChannel, channel: str, step: str, version: str
    ) -> Optional[str]:
        """Why a version cannot be approved; None when it verifies.

        The version's release record is fetched and verified again, against
        the channel's cached index, the repository it distributes the step
        from and the signer keys the cached index tree carries — the same
        check :meth:`_verify_step_release` runs at refresh.

        Args:
            accepted: The accepted channel the version belongs to.
            channel: The channel's name.
            step: The step's name.
            version: The version.

        Returns:
            None when the record verified; the reason it did not when the
            version must keep its state.
        """
        commit = self.index_commit(channel)
        index = self.cached_index(channel)
        if index is None:
            return "the channel's cached index is unreadable"
        try:
            repository, _entry = index.step(step)
        except KeyError:
            return f"the cached index distributes no step {step!r}"
        keys = {
            fingerprint: pem
            for pem, fingerprint in _carried_keys(self._index_tree(channel, commit))
        }
        try:
            return self._verify_step_release(accepted, repository, step, version, keys)
        except ChannelCacheError as exc:
            return str(exc)

    def withdraw(self, channel: str, step: str, version: str, reason: str) -> str:
        """Withdraw a version of a step, recording the reason.

        A version the channel never offered is refused: withdrawal is the
        security action of this API, so a typo'd or non-canonical spelling
        (``01.2.3``, say) must fail loudly rather than tombstone a version
        that keeps resolving.  A version the channel *does* offer may be
        withdrawn even when no admission entry exists for it — its release
        could not be fetched or verified, so it was never processed — so
        an operator can tombstone a known-bad version they can see in the
        index; the withdrawal is recorded exactly as for a processed one.

        Args:
            channel: The channel's name.
            step: The step's name.
            version: The version.
            reason: Why the version is withdrawn.

        Returns:
            The version's new state ("withdrawn").

        Raises:
            ChannelCacheError: If the channel was never refreshed, the
                version is not spelled canonically, the step or version
                is not one the channel offered, or the version was withdrawn
                with a reason before.
        """
        _check_version(version)
        with self._channel_lock(channel):
            if not self.index_commit(channel):
                raise ChannelCacheError(f"channel {channel!r} was never refreshed")
            admission = self.admission(channel)
            states = admission.get(step)
            if states is None:
                # A step whose every offered version was unverifiable so
                # far leaves no admission entry at all; it may still be
                # one the channel offers, so check before refusing.
                if not self._is_offered(channel, step, version):
                    raise ChannelCacheError(
                        f"channel {channel!r} offers no step {step!r}"
                    )
                states = admission[step] = {}
            if version not in states and not self._is_offered(channel, step, version):
                raise ChannelCacheError(
                    f"channel {channel!r} offers no {step} {version}: a "
                    "withdrawal refuses a version the channel never offered"
                )
            reasons = self.reasons(channel)
            recorded = reasons.get(f"{step}/{version}")
            if states.get(version) == WITHDRAWN and recorded:
                raise ChannelCacheError(
                    f"{step} {version} is already withdrawn: {recorded}"
                )
            states[version] = WITHDRAWN
            self._write_admission(channel, admission)
            reasons[f"{step}/{version}"] = reason
            _atomic_write(
                self._channel_dir(channel) / "reasons.json", _json_bytes(reasons)
            )
            # A withdrawn version is no longer held: drop its held reason,
            # so the recorded reasons track the state.
            held = self.held_reasons(channel)
            if step in held:
                held[step].pop(version, None)
                held = {name: reasons_ for name, reasons_ in held.items() if reasons_}
                _atomic_write(
                    self._channel_dir(channel) / "held.json", _json_bytes(held)
                )
        return WITHDRAWN

    def _step_states(
        self, channel: str, step: str
    ) -> Tuple[Dict[str, Dict[str, str]], Dict[str, str]]:
        """The admission state and one step's versions, checked to exist."""
        if not self.index_commit(channel):
            raise ChannelCacheError(f"channel {channel!r} was never refreshed")
        admission = self.admission(channel)
        if step in admission:
            return admission, admission[step]
        if step in self.pinned_offered(channel, self.index_commit(channel)):
            return admission, {}
        raise ChannelCacheError(f"channel {channel!r} offers no step {step!r}")

    def _is_offered(self, channel: str, step: str, version: str) -> bool:
        """Whether the channel's cached index offers ``step`` at ``version``.

        The offered versions are the withdrawal's source of truth (the
        admission state only records versions that were processed): the
        pinned offered list of the cached index identity first, then the
        cached index entry's exact ``versions`` list — a cache written by
        an older server may pin nothing.  A ``range:`` entry with no
        pinned list offers nothing this check can confirm.
        """
        commit = self.index_commit(channel)
        if commit and version in self.pinned_offered(channel, commit).get(step, ()):
            return True
        index = self.cached_index(channel)
        if index is None:
            return False
        try:
            _repository, entry = index.step(step)
        except KeyError:
            return False
        return version in entry.versions

    def _write_admission(
        self, channel: str, admission: Mapping[str, Mapping[str, str]]
    ) -> None:
        _atomic_write(
            self._channel_dir(channel) / "admission.json",
            _json_bytes({step: dict(states) for step, states in admission.items()}),
        )


def _gate_json(gate: ChannelGate) -> bytes:
    """The canonical JSON of a gate's fields, as stored beside the state.

    Two gates render the same bytes exactly when their fields are equal, so
    a refresh can tell a gate that changed from one that did not.
    """
    auto_admit = None
    if gate.auto_admit is not None:
        auto_admit = ",".join(
            f"{clause.operator}{'.'.join(str(part) for part in clause.version)}"
            for clause in gate.auto_admit.clauses
        )
    return _json_bytes(
        {
            "auto_admit": auto_admit,
            "manual_approval": gate.manual_approval,
            "checks": list(gate.checks),
            "hold_majors": gate.hold_majors,
        }
    )


def _same_uri(recorded: str, accepted: str) -> bool:
    """Whether two channel uris name the same source.

    An exact match, or the git source comparison for two spellings of one
    repository; an ``oci+`` or ``pypi+`` location matches only exactly.
    """
    return recorded == accepted or same_source(recorded, accepted)


def _check_version(version: str) -> None:
    """Refuse a version that is not canonical ``MAJOR.MINOR.PATCH``.

    No leading zeros: a version has exactly one spelling, so ``01.2.3``
    cannot be tombstoned (or approved) as an alias of ``1.2.3`` while the
    real version keeps its state.

    Raises:
        ChannelCacheError: If ``version`` is not canonical.
    """
    if not _VERSION_RE.fullmatch(version):
        raise ChannelCacheError(
            f"version {version!r} must be a canonical MAJOR.MINOR.PATCH "
            "(no leading zeros)"
        )


def _carried_keys(tree: Path) -> List[Tuple[bytes, str]]:
    """The ``(pem, fingerprint)`` pairs the channel repo carries in ``keys/``."""
    carried: List[Tuple[bytes, str]] = []
    keys_dir = tree / "keys"
    if not keys_dir.is_dir():
        return carried
    for path in sorted(keys_dir.glob("*.pem")):
        try:
            pem = path.read_bytes()
            carried.append((pem, public_key_fingerprint(pem)))
        except (OSError, SignatureError) as exc:
            logger.warning("cannot read the channel key %s: %s", path, exc)
    return carried


def pinned_offered_versions(state_path: Path) -> Dict[str, List[str]]:
    """The offered versions pinned for one index identity, ``{step: [version]}``.

    Reads the server-state file a refresh of that identity wrote
    (``channels/<name>/offered/<commit>.json``, see
    :meth:`ChannelCache._offered_path`): the concrete version list every
    ``range:`` entry was resolved to (and every exact ``versions`` list,
    recorded the same way), so a lookup reads what the index commit the
    space accepted offers, never the step repository's live tags.  The same
    file name inside a fetched index tree means nothing and is never read.

    Args:
        state_path: The state file path of one channel and index identity.

    Returns:
        The pinned lists, ascending as versions; empty when the file
        carries none (an identity never refreshed).

    Raises:
        ChannelCacheError: If the file exists but cannot be read, parsed or
            shaped, naming the file.
    """
    path = Path(state_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ChannelCacheError(
            f"cannot read the state file {path}: {exc}; {_REPAIR}"
        ) from exc
    if not isinstance(data, dict):
        raise ChannelCacheError(
            f"the state file {path} does not hold the shape this server wrote; "
            f"{_REPAIR}"
        )
    pinned: Dict[str, List[str]] = {}
    for step, versions in data.items():
        if not isinstance(step, str) or not isinstance(versions, list):
            raise ChannelCacheError(
                f"the state file {path} does not hold the shape this server wrote; "
                f"{_REPAIR}"
            )
        for version in versions:
            if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
                raise ChannelCacheError(
                    f"the state file {path} does not hold the shape this "
                    f"server wrote; {_REPAIR}"
                )
        pinned[step] = sorted(versions, key=parse_version)
    return pinned


def _offered_versions(
    uri: str,
    step: str,
    entry: ChannelStep,
    mirrors: Optional[List[ChannelMirror]] = None,
) -> Optional[List[str]]:
    """The versions the index offers for ``step``, ascending.

    An exact ``versions`` list is taken as written; a ``range`` is resolved
    against the repository's ``<step>/v*`` tags, listed through the mirror
    rewrites of ``uri`` (then ``uri`` itself) like every other fetch.
    Called at refresh time only — a lookup reads the pinned list
    (:func:`pinned_offered_versions`) instead.

    Args:
        uri: The repository the index distributes ``step`` from.
        step: The step's name.
        entry: The index entry distributing the step.
        mirrors: The deployment's mirror rules; the setting's when None.

    Returns:
        The offered versions, ascending as versions, or None when no
        candidate location's tags could be listed — the caller leaves the
        step out of this refresh and retries on the next one, rather than
        failing the channel.
    """
    if entry.versions:
        return sorted(entry.versions, key=parse_version)
    if mirrors is None:
        mirrors = channel_mirrors()
    tags: Optional[List[str]] = None
    errors: List[str] = []
    for candidate in mirror_candidates(uri, mirrors):
        try:
            tags = list_git_tags(fetch_uri(candidate))
            break
        except Exception as exc:  # noqa: BLE001 - reported, retried next refresh
            errors.append(f"{candidate}: {exc}")
    if tags is None:
        logger.warning(
            "cannot list the tags of %s to resolve the range of %s "
            "(tried: %s); the step is left out of this refresh and "
            "retried on the next one",
            uri,
            step,
            "; ".join(errors),
        )
        return None
    offered: List[str] = []
    for tag in tags:
        parsed = parse_tag(tag)
        if parsed is None or parsed[0] != step:
            continue
        if VersionRange(entry.range).matches(parsed[1]):
            offered.append(parsed[1])
    return sorted(offered, key=parse_version)


def _json_bytes(data: object) -> bytes:
    """The UTF-8 JSON encoding of ``data``, keys sorted, separators compact."""
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _atomic_write(target: Path, data: bytes) -> None:
    """Write ``data`` to ``target`` atomically (a reader sees all or nothing).

    The file and its directory are fsynced, so a crash of the host cannot
    leave a truncated state file behind.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
