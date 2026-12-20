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
the previous cached index.

Layout, under the catalogue store root (the existing catalogue cache
setting)::

    <root>/channels/<name>/index/<commit>/    the channel repo's tree
    <root>/channels/<name>/index.json         the recorded index commit
    <root>/channels/<name>/admission.json     {step: {version: state}}
    <root>/channels/<name>/reasons.json       withdrawal reasons, if any

A step repo's verified trees land in the shared catalogue store, where step
resolution finds them.  A space's subscription state is kept next to that
space's own catalogue trees, under its store scope::

    <root>/space-<hash>/channels/<name>.json  the accepted index commit

The channel repo carries the public keys the channel vouches for, as
``keys/<fingerprint>.pem``: its own ``channel.yaml`` signers (which the
deployment's ``accepted_channels`` pins by fingerprint) and every
repository's step release signer (the ``signer`` fingerprint of the index's
``repositories`` entries).
"""

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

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
    verify_step_release,
)
from gbserver.catalogue.channels_config import (
    AcceptedChannel,
    SpaceChannel,
    accepted_channels,
    admit_decision,
)
from gbserver.catalogue.settings import catalogue_settings
from gbserver.catalogue.store import (
    CatalogueStore,
    FetchError,
    fetch_commit_tree,
    fetch_git_record,
    list_git_tags,
    resolve_head,
    space_scope,
)
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: The states a version may be in, in ``admission.json``.
ADMITTED = "admitted"
PENDING = "pending"
REJECTED = "rejected"
WITHDRAWN = "withdrawn"

#: The schedules :func:`due` understands without a cron library.
_SCHEDULES = {
    "@hourly": timedelta(hours=1),
    "@daily": timedelta(days=1),
    "@weekly": timedelta(weeks=1),
}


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
    """

    channel: str
    index_commit: str
    previous_commit: str
    versions: Mapping[str, Mapping[str, str]]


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
        data_dir = os.environ.get("GBSERVER_DATA_DIR") or str(
            Path.home() / ".gbserver"
        )
        return cls(Path(data_dir) / "catalogues")

    # ── paths ────────────────────────────────────────────────────────────

    def _channel_dir(self, name: str) -> Path:
        return self.root / "channels" / name

    def _index_tree(self, name: str, commit: str) -> Path:
        return self._channel_dir(name) / "index" / commit

    # ── reading state ────────────────────────────────────────────────────

    def index_commit(self, name: str) -> str:
        """The channel's cached index commit, "" when it was never refreshed."""
        try:
            data = json.loads(
                (self._channel_dir(name) / "index.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return ""
        commit = data.get("index_commit") if isinstance(data, dict) else None
        return commit if isinstance(commit, str) else ""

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

    def admission(self, name: str) -> Dict[str, Dict[str, str]]:
        """The channel's admission state, ``{step: {version: state}}``."""
        try:
            data = json.loads(
                (self._channel_dir(name) / "admission.json").read_text(
                    encoding="utf-8"
                )
            )
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        states: Dict[str, Dict[str, str]] = {}
        for step, versions in data.items():
            if isinstance(step, str) and isinstance(versions, dict):
                states[step] = {
                    str(version): str(state)
                    for version, state in versions.items()
                    if isinstance(version, str)
                }
        return states

    def status(self, name: str) -> Dict[str, object]:
        """The channel's cached index commit and admission state."""
        return {
            "channel": name,
            "index_commit": self.index_commit(name),
            "versions": self.admission(name),
        }

    def reasons(self, name: str) -> Dict[str, str]:
        """The channel's withdrawal reasons, ``{"step/version": reason}``."""
        try:
            data = json.loads(
                (self._channel_dir(name) / "reasons.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            str(key): str(value) for key, value in data.items() if value is not None
        }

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

        The channel repo's tip is fetched, its ``channel.yaml`` verified
        against the accepted key fingerprints, and the index checked against
        every other accepted channel's cached index: a repository URI or
        channel name claimed by two accepted channels is refused.  Only then
        is the index recorded and every new step version run through the
        channel's gate.  Any failure before that keeps the previous cached
        index, admission state and commit.

        Args:
            accepted: The accepted channel to refresh.
            all_accepted: Every accepted channel of the deployment, for the
                overlap check; the setting's when None.

        Returns:
            What the refresh did.

        Raises:
            ChannelCacheError: If the repo cannot be fetched, the index does
                not verify or names another channel, another accepted
                channel claims a repository or the name, or a repository's
                signer key is missing from the channel repo.
        """
        if all_accepted is None:
            all_accepted = accepted_channels()
        try:
            commit = resolve_head(accepted.uri)
            tree = self._index_tree(accepted.name, commit)
            fetch_commit_tree(accepted.uri, commit, tree)
        except FetchError as exc:
            raise ChannelCacheError(
                f"channel {accepted.name!r}: cannot fetch {accepted.uri}: {exc}"
            ) from exc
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
        previous = self.index_commit(accepted.name)
        admission = self.admission(accepted.name)
        self._admit(accepted, index, tree, admission)
        # A step the index offers but nothing was decided for (every version
        # withdrawn or unverifiable) leaves no empty entry behind.
        admission = {
            step: states for step, states in admission.items() if states
        }
        channel_dir = self._channel_dir(accepted.name)
        channel_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write(
            channel_dir / "admission.json", _json_bytes(admission)
        )
        _atomic_write(
            channel_dir / "index.json", _json_bytes({"index_commit": commit})
        )
        return RefreshResult(
            channel=accepted.name,
            index_commit=commit,
            previous_commit=previous,
            versions={step: dict(states) for step, states in admission.items()},
        )

    def _verify_index(
        self, tree: Path, index: ChannelIndex, accepted: AcceptedChannel
    ) -> None:
        """Verify ``channel.yaml`` with an accepted key the repo carries.

        The channel repo carries its signers' public keys as
        ``keys/<fingerprint>.pem``; only a key whose fingerprint the
        deployment accepted may verify the index.
        """
        try:
            signature = (tree / "channel.yaml.sig").read_text(
                encoding="utf-8"
            ).strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise ChannelCacheError(
                f"channel {accepted.name!r}: cannot read the index signature: {exc}"
            ) from exc
        if not signature:
            raise ChannelCacheError(
                f"channel {accepted.name!r}: the index signature is empty"
            )
        verified = False
        for pem, fingerprint in _carried_keys(tree):
            if fingerprint not in accepted.keys:
                continue
            try:
                verify_channel_index(index, signature, pem)
            except SignatureError:
                continue
            verified = True
            break
        if not verified:
            raise ChannelCacheError(
                f"channel {accepted.name!r}: no accepted key verified the "
                f"index (accepted fingerprints: {', '.join(accepted.keys)})"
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

    def _admit(
        self,
        accepted: AcceptedChannel,
        index: ChannelIndex,
        tree: Path,
        admission: Dict[str, Dict[str, str]],
    ) -> None:
        """Run the gate over every version the index offers, in order.

        A version already in the admission state keeps its state (pending
        stays pending until approved); a version in the index's withdrawn
        list becomes withdrawn, and a withdrawn version never moves back.
        A new version is verified against its step release record first: one
        that cannot be fetched or verified is left out, to be retried on the
        next refresh.
        """
        keys = {
            fingerprint: pem for pem, fingerprint in _carried_keys(tree)
        }
        for repository in index.repositories:
            for step_name, step in sorted(repository.steps.items()):
                states = admission.setdefault(step_name, {})
                for version in _offered_versions(repository.uri, step_name, step):
                    current = states.get(version)
                    if current == WITHDRAWN:
                        continue
                    if version in step.withdrawn:
                        states[version] = WITHDRAWN
                        continue
                    if current in (ADMITTED, PENDING, REJECTED):
                        continue
                    if not self._verify_step_release(
                        accepted, repository, step_name, version, keys
                    ):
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

    def _verify_step_release(
        self,
        accepted: AcceptedChannel,
        repository: ChannelRepository,
        step: str,
        version: str,
        keys: Dict[str, bytes],
    ) -> bool:
        """Fetch and verify the step release record of one version.

        The record is read from the repository's records location (the
        repository itself by default), as ``<step>/<version>.json`` and
        ``.sig``, verified with the repository's signer key (carried by the
        channel repo), and checked against the step repo's tree at the
        commit the record names.  The tree lands in the shared catalogue
        store, where step resolution finds it.

        Returns:
            Whether the record verified; a failure is logged, never raised,
            so one broken release does not block the channel.
        """
        where = f"channel {accepted.name!r}: step {step} {version}"
        pem = keys.get(repository.signer)
        if pem is None:
            raise ChannelCacheError(
                f"{where}: the channel repo carries no key for the "
                f"repository's signer {repository.signer!r}"
            )
        records_uri = repository.records or repository.uri
        try:
            record_json, signature = fetch_git_record(records_uri, step, version)
        except Exception as exc:  # noqa: BLE001 - logged, retried next refresh
            logger.warning("%s: cannot fetch the release record: %s", where, exc)
            return False
        try:
            record = StepReleaseRecord.from_json(record_json)
            if not same_source(record.source, repository.uri):
                raise ReleaseError(
                    f"the record names source {record.source!r}, not the "
                    f"repository {repository.uri!r}"
                )
            self._store.fetch(repository.uri, record.commit)
            verify_step_release(
                record_json,
                signature,
                pem,
                self._store.tree_dir(repository.uri, record.commit),
            )
        except Exception as exc:  # noqa: BLE001 - logged, retried next refresh
            logger.warning("%s: the release record does not verify: %s", where, exc)
            return False
        return True

    # ── approve / withdraw ───────────────────────────────────────────────

    def approve(self, channel: str, step: str, version: str) -> str:
        """Approve a pending (or rejected) version of a step.

        Args:
            channel: The channel's name.
            step: The step's name.
            version: The version.

        Returns:
            The version's new state ("admitted").

        Raises:
            ChannelCacheError: If the channel was never refreshed, or the
                step or version is not one it offered, or the version was
                withdrawn (a withdrawn version never comes back).
        """
        admission, states = self._step_states(channel, step)
        current = states.get(version)
        if current is None:
            raise ChannelCacheError(
                f"channel {channel!r} offers no {step} {version}"
            )
        if current == WITHDRAWN:
            raise ChannelCacheError(
                f"cannot approve {step} {version}: a withdrawn version never "
                "comes back"
            )
        if current != ADMITTED:
            states[version] = ADMITTED
            self._write_admission(channel, admission)
        return ADMITTED

    def withdraw(self, channel: str, step: str, version: str, reason: str) -> str:
        """Withdraw a version of a step, recording the reason.

        Args:
            channel: The channel's name.
            step: The step's name.
            version: The version.
            reason: Why the version is withdrawn.

        Returns:
            The version's new state ("withdrawn").

        Raises:
            ChannelCacheError: If the channel was never refreshed, or the
                step is not one it offers.
        """
        admission, states = self._step_states(channel, step)
        states[version] = WITHDRAWN
        self._write_admission(channel, admission)
        reasons = self.reasons(channel)
        reasons[f"{step}/{version}"] = reason
        _atomic_write(
            self._channel_dir(channel) / "reasons.json", _json_bytes(reasons)
        )
        return WITHDRAWN

    def _step_states(
        self, channel: str, step: str
    ) -> Tuple[Dict[str, Dict[str, str]], Dict[str, str]]:
        """The admission state and one step's versions, checked to exist."""
        if not self.index_commit(channel):
            raise ChannelCacheError(f"channel {channel!r} was never refreshed")
        admission = self.admission(channel)
        if step not in admission:
            raise ChannelCacheError(
                f"channel {channel!r} offers no step {step!r}"
            )
        return admission, admission[step]

    def _write_admission(
        self, channel: str, admission: Mapping[str, Mapping[str, str]]
    ) -> None:
        _atomic_write(
            self._channel_dir(channel) / "admission.json",
            _json_bytes(
                {step: dict(states) for step, states in admission.items()}
            ),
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


def _offered_versions(uri: str, step: str, entry: ChannelStep) -> List[str]:
    """The versions the index offers for ``step``, ascending.

    An exact ``versions`` list is taken as written; a ``range`` is resolved
    against the repository's ``<step>/v*`` tags.
    """
    if entry.versions:
        return sorted(entry.versions)
    offered: List[str] = []
    try:
        tags = list_git_tags(uri)
    except Exception as exc:  # noqa: BLE001 - the refresh reports it
        raise ChannelCacheError(
            f"cannot list the tags of {uri} to resolve the range of {step}: {exc}"
        ) from exc
    for tag in tags:
        parsed = parse_tag(tag)
        if parsed is None or parsed[0] != step:
            continue
        if VersionRange(entry.range).matches(parsed[1]):
            offered.append(parsed[1])
    return sorted(offered)


def _json_bytes(data: object) -> bytes:
    """The UTF-8 JSON encoding of ``data``, keys sorted, separators compact."""
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _atomic_write(target: Path, data: bytes) -> None:
    """Write ``data`` to ``target`` atomically (a reader sees all or nothing)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
