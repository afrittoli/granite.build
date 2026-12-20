#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The channel cache: refresh, overlap, admission state, space updates.

Channel and step repos are working git repos under ``git+file://`` URIs,
signed with keys from :func:`gbcommon.catalogue.signing.generate_keypair`;
the channel repo carries its own key and its repositories' signer keys as
``keys/<fingerprint>.pem``, as the cache expects.
"""

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from libgbtest.catalogue import (
    new_keypair,
    release_channel,
    release_step,
)

from gbcommon.catalogue.channel import load_channel_index, sign_channel_index
from gbcommon.catalogue.signing import public_key_fingerprint
from gbserver.catalogue.channel_cache import (
    ADMITTED,
    PENDING,
    WITHDRAWN,
    ChannelCache,
    ChannelCacheError,
    due,
)
from gbserver.catalogue.channels_config import (
    SpaceChannel,
    parse_accepted_channels,
)

pytestmark = pytest.mark.standalone

STEP = "eval/score"


def _accepted(channel, gate=None, name=None):
    """The channel as an ``accepted_channels`` entry, parsed and checked."""
    entry = {
        "name": name or channel.name,
        "uri": channel.uri,
        "keys": [channel.fingerprint],
    }
    if gate is not None:
        entry["gate"] = gate
    return parse_accepted_channels([entry])[0]


def _publish(channel, step, spec, **kwargs):
    """Publish an index distributing ``step`` with the step spec (``spec``)."""
    return channel.publish(
        channel.index([step.repository_entry(steps={STEP: spec})]),
        keys={public_key_fingerprint(step.public_key.read_bytes()): step.public_key},
        **kwargs,
    )


def test_refresh_admits_a_range_resolved_from_tags(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0", "2.0.0"))
    channel = release_channel(tmp_path)
    commit = _publish(channel, step, {"range": ">=1,<2"})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1,<2"})

    result = cache.refresh(accepted, [accepted])

    assert result.index_commit == commit
    assert result.previous_commit == ""
    # The range is resolved against the repo's <step>/v* tags: 1.0.0 and
    # 1.1.0 are offered and admitted, the out-of-range 2.0.0 tag is not.
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}}
    assert cache.index_commit(channel.name) == commit
    assert cache.admission(channel.name) == result.versions


def test_refresh_takes_an_exact_versions_list(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED}}


def test_bad_signature_keeps_the_old_index(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    first = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])

    # A new index, signed by a key the deployment did not accept.
    step.release("1.1.0")
    mallory_private, _mallory_public = new_keypair(tmp_path, "mallory")
    wrong = sign_channel_index(
        load_channel_index(channel.work), mallory_private.read_bytes()
    )
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]}, signature=wrong)

    with pytest.raises(ChannelCacheError, match="no accepted key verified"):
        cache.refresh(accepted, [accepted])
    assert cache.index_commit(channel.name) == first
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}


def test_a_repository_claimed_by_two_channels_is_refused(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    acme = release_channel(tmp_path, name="acme")
    other = release_channel(tmp_path, name="other", key_stem="channel-other")
    _publish(acme, step, {"versions": ["1.0.0"]})
    _publish(other, step, {"versions": ["1.0.0"]})
    accepted_acme = _accepted(acme)
    accepted_other = _accepted(other)
    cache = ChannelCache(tmp_path / "store")

    cache.refresh(accepted_acme, [accepted_acme, accepted_other])
    with pytest.raises(ChannelCacheError, match="is claimed by both") as refused:
        cache.refresh(accepted_other, [accepted_acme, accepted_other])
    # The error names both channels that claim the repository.
    assert "'acme'" in str(refused.value) and "'other'" in str(refused.value)
    # The refused refresh cached nothing of the second channel.
    assert cache.index_commit("other") == ""
    assert cache.admission("other") == {}


def test_withdrawn_versions_never_come_back(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    _publish(channel, step, {"range": ">=1", "withdrawn": ["1.1.0"]})
    result = cache.refresh(accepted, [accepted])
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": WITHDRAWN}}

    # The index drops the withdrawal: the version stays withdrawn.
    _publish(channel, step, {"range": ">=1"})
    result = cache.refresh(accepted, [accepted])
    assert result.versions[STEP]["1.1.0"] == WITHDRAWN

    # An admin withdrawal behaves the same, and records its reason.
    cache.withdraw(channel.name, STEP, "1.0.0", "broken upstream")
    assert cache.admission(channel.name)[STEP]["1.0.0"] == WITHDRAWN
    assert cache.reasons(channel.name) == {f"{STEP}/1.0.0": "broken upstream"}
    with pytest.raises(ChannelCacheError, match="never comes back"):
        cache.approve(channel.name, STEP, "1.0.0")


def test_pending_then_approve(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    # The version is outside the auto-admit range and waits for an approval.
    accepted = _accepted(
        channel, gate={"auto_admit": ">=2", "manual_approval": True}
    )

    result = cache.refresh(accepted, [accepted])
    assert result.versions == {STEP: {"1.0.0": PENDING}}

    state = cache.approve(channel.name, STEP, "1.0.0")
    assert state == ADMITTED
    assert cache.status(channel.name)["versions"] == {STEP: {"1.0.0": ADMITTED}}

    # Approving a version the channel does not offer is refused.
    with pytest.raises(ChannelCacheError, match="offers no"):
        cache.approve(channel.name, STEP, "9.9.9")


def test_hold_majors_keeps_a_new_major_pending(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"range": ">=1,<3"})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(
        channel,
        gate={"auto_admit": ">=1,<3", "manual_approval": True, "hold_majors": True},
    )

    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}

    # A new major is in the auto-admit range but held back.
    step.release("2.0.0")
    _publish(channel, step, {"range": ">=1,<3"})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {
        STEP: {"1.0.0": ADMITTED, "2.0.0": PENDING}
    }

    # Without hold_majors the same major is admitted.
    other = release_channel(tmp_path, name="loose", key_stem="channel-loose")
    step.release("2.1.0")
    _publish(other, step, {"range": ">=1,<3"})
    accepted_loose = _accepted(
        other, gate={"auto_admit": ">=1,<3", "hold_majors": False}, name="loose"
    )
    cache.refresh(accepted_loose, [accepted_loose])
    assert cache.admission("loose") == {
        STEP: {"1.0.0": ADMITTED, "2.0.0": ADMITTED, "2.1.0": ADMITTED}
    }


def test_space_accepts_an_index_only_after_a_successful_refresh(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    first = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})

    with pytest.raises(ChannelCacheError, match="never refreshed"):
        cache.update_space("demo", channel.name)

    cache.refresh(accepted, [accepted])
    assert cache.update_space("demo", channel.name) == first
    assert cache.space_commit("demo", channel.name) == first

    # A refresh that fails (a tampered index) leaves the space's accepted
    # commit alone: the update only runs after a successful refresh.
    mallory_private, _mallory_public = new_keypair(tmp_path, "mallory")
    wrong = sign_channel_index(
        load_channel_index(channel.work), mallory_private.read_bytes()
    )
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]}, signature=wrong)
    with pytest.raises(ChannelCacheError, match="no accepted key verified"):
        cache.refresh(accepted, [accepted])
    assert cache.space_commit("demo", channel.name) == first
    assert cache.index_commit(channel.name) == first


def test_update_space_moves_to_the_new_index(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    first = _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    cache.update_space("demo", channel.name)
    assert cache.space_commit("demo", channel.name) == first

    step.release("1.1.0")
    second = _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
    result = cache.refresh(accepted, [accepted])
    assert result.previous_commit == first
    assert cache.update_space("demo", channel.name) == second
    assert cache.space_commit("demo", channel.name) == second


def test_due_reads_the_schedule(tmp_path: Path) -> None:
    now = datetime(2026, 12, 20, 12, 0, 0)
    # Without a schedule a subscription is always due.
    unscheduled = SpaceChannel(name="acme")
    assert due(unscheduled, None, now)
    assert due(unscheduled, now - timedelta(minutes=1), now)
    hourly = SpaceChannel(name="acme", schedule="@hourly")
    assert due(hourly, None, now)
    assert not due(hourly, now - timedelta(minutes=59), now)
    assert due(hourly, now - timedelta(hours=1), now)
    assert due(SpaceChannel(name="acme", schedule="@daily"), now - timedelta(days=1), now)
    assert not due(
        SpaceChannel(name="acme", schedule="@daily"), now - timedelta(hours=23), now
    )
    assert due(
        SpaceChannel(name="acme", schedule="@weekly"),
        now - timedelta(weeks=1),
        now,
    )
    # A cron string cannot be read without a cron library: refused, not
    # silently never (or always) run.
    with pytest.raises(ChannelCacheError, match="unsupported schedule"):
        due(SpaceChannel(name="acme", schedule="0 6 * * *"), None, now)
