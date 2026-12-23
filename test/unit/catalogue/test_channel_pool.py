#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The channel pool: channel-qualified resolution, narrowing, locks, lineage.

Channel and step repos are working git repos under ``git+file://`` URIs,
signed with keys from :func:`gbcommon.catalogue.signing.generate_keypair`,
as in ``test_channel_cache.py``; nothing here touches the network.
"""

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
import yaml
from libgbtest.catalogue import (
    git,
    new_keypair,
    release_channel,
    release_step,
    step_definition,
)

from gbcommon.catalogue.lockfile import LockEntry
from gbcommon.catalogue.signing import public_key_fingerprint, sign_blob
from gbcommon.catalogue.steprelease import (
    StepReleaseRecord,
    build_step_release_record,
)
from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.build.space import Space
from gbserver.catalogue import channel_cache
from gbserver.catalogue.channel_cache import ADMITTED, PENDING, ChannelCache
from gbserver.catalogue.channel_pool import ChannelPool
from gbserver.catalogue.channels_config import (
    AcceptedChannel,
    ChannelGate,
    Narrow,
    SpaceChannel,
    parse_accepted_channels,
    parse_space_channels,
    project_channel,
)
from gbserver.catalogue.errors import CatalogueError, NoSuchStep
from gbserver.catalogue.semver_range import parse as parse_range
from gbserver.catalogue.settings import override_catalogue_settings
from gbserver.catalogue.store import CatalogueStore, fetch_uri
from gbserver.types.deployment import GBServerDeploymentSettings

pytestmark = pytest.mark.standalone

STEP = "eval/score"
SPACE = "demo"


def _step_repo(tmp_path: Path, step: str = STEP, versions=()):
    """A step repo whose every release carries a bash implementation.

    Each version's tree holds ``<step>/definition.yaml`` and a
    ``bash-v<major>`` implementation whose ``step.yaml`` implements the step
    at that major and admits the ``Bash`` env, plus a marker naming the
    version, so one release's resolution is told apart from another's.
    """
    released = release_step(tmp_path, step=step, versions=())
    for version in versions:
        major = int(version.split(".")[0])
        impl = released.work / step / f"bash-v{major}"
        impl.mkdir(parents=True, exist_ok=True)
        (impl / "step.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": step.rsplit("/", 1)[-1],
                    "version": "v1",
                    "type": "custom",
                    "implements": f"{step}@{major}",
                    "environment_configs": {"Bash": {}},
                }
            )
        )
        (impl / "marker.txt").write_text(f"{step}:{version}")
        released.release(version)
    return released


def _publish(channel, step, spec):
    """Publish an index distributing ``step`` with the step spec (``spec``)."""
    return channel.publish(
        channel.index([step.repository_entry(steps={STEP: spec})]),
        keys={public_key_fingerprint(step.public_key.read_bytes()): step.public_key},
    )


def _accepted(channel, gate=None):
    """The channel as an ``accepted_channels`` entry, parsed and checked."""
    entry = {
        "name": channel.name,
        "uri": channel.uri,
        "keys": [channel.fingerprint],
    }
    if gate is not None:
        entry["gate"] = gate
    return parse_accepted_channels([entry])[0]


def _pool(
    tmp_path: Path,
    step,
    spec,
    gate=None,
    narrow=None,
    space: str = SPACE,
):
    """A refreshed cache and the pool of a space subscribing to the channel.

    The channel publishes ``spec`` (the step's index entry), the cache
    refreshes it, the space accepts the index, and the pool subscribes to
    the channel, narrowed by ``narrow`` when given.
    """
    channel = release_channel(tmp_path)
    _publish(channel, step, spec)
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate=gate)
    cache.refresh(accepted, [accepted])
    cache.update_space(space, channel.name)
    pool = ChannelPool(space, [SpaceChannel(name=channel.name, narrow=narrow)], cache)
    return pool, channel, accepted, cache


def test_lookup_picks_the_newest_admitted_version(tmp_path: Path) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "1.1.0"))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path, step, {"versions": ["1.0.0", "1.1.0"]}, gate={"auto_admit": ">=1"}
    )

    hit = pool.lookup(channel.name, STEP, 1)

    assert hit.channel == channel.name
    assert hit.step == STEP
    assert hit.version == "1.1.0"
    assert hit.major == 1
    assert hit.repository == step.uri
    assert len(hit.commit) == 40
    assert hit.content_hash.startswith("sha256:")
    # The hit carries the local checkout of the step tree at that commit,
    # its content hash verified: the marker names the picked release.
    assert (hit.path / "definition.yaml").is_file()
    assert (hit.path / "bash-v1" / "marker.txt").read_text() == f"{STEP}:1.1.0"
    assert hit.tree / STEP == hit.path


def test_lookup_filters_by_major_and_requirement(tmp_path: Path) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "1.1.0", "2.0.0"))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path,
        step,
        {"versions": ["1.0.0", "1.1.0", "2.0.0"]},
        # hold_majors off, or the gate never admits the second major.
        gate={"auto_admit": ">=1", "hold_majors": False},
    )

    assert pool.lookup(channel.name, STEP).version == "2.0.0"
    assert pool.lookup(channel.name, STEP, 1).version == "1.1.0"
    assert pool.lookup(channel.name, STEP, 2).version == "2.0.0"
    assert pool.lookup(channel.name, STEP, 1, "<1.1").version == "1.0.0"
    assert pool.lookup(channel.name, STEP, 1, ">=1.1").version == "1.1.0"


def test_lookup_refuses_a_channel_the_space_does_not_subscribe_to(
    tmp_path: Path,
) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path, step, {"versions": ["1.0.0"]}, gate={"auto_admit": ">=1"}
    )

    with pytest.raises(CatalogueError, match="subscribes to no channel") as refused:
        pool.lookup("other", STEP, 1)
    # The error names the subscriptions.
    assert channel.name in str(refused.value)


def test_lookup_honours_the_space_narrowing(tmp_path: Path) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "2.0.0"))
    narrow = Narrow(steps=(STEP,), caps={STEP: parse_range("<2")})
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path,
        step,
        {"versions": ["1.0.0", "2.0.0"]},
        gate={"auto_admit": ">=1", "hold_majors": False},
        narrow=narrow,
    )

    # The cap keeps the lookup off 2.0.0, whatever the gate admitted.
    assert pool.lookup(channel.name, STEP).version == "1.0.0"
    with pytest.raises(CatalogueError, match="no version of"):
        pool.lookup(channel.name, STEP, 2)

    # A step the channel does not have is reported with those it has.
    with pytest.raises(NoSuchStep, match=f"no step 'train/other'; .*{STEP}"):
        pool.lookup(channel.name, "train/other", 1)


def test_lookup_reads_the_index_the_space_accepted(tmp_path: Path) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, accepted, cache = _pool(
        tmp_path, step, {"versions": ["1.0.0"]}, gate={"auto_admit": ">=1"}
    )

    # A newer release is published and the server refreshes, but the space
    # still accepts the old index: the lookup offers 1.0.0 only.
    step.release("1.1.0")
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name)[STEP]["1.1.0"] == ADMITTED
    assert pool.lookup(channel.name, STEP, 1).version == "1.0.0"

    # Once the space accepts the new index, the lookup moves with it.
    cache.update_space(SPACE, channel.name)
    assert pool.lookup(channel.name, STEP, 1).version == "1.1.0"


def test_a_range_entry_is_pinned_to_the_accepted_index(tmp_path: Path) -> None:
    """A ``range:`` entry's versions are pinned at refresh, not re-resolved.

    The step repository pushing a new in-range tag changes nothing for a
    space whose accepted index commit predates it — not even after the
    server refreshes — and a lookup never lists the repository's live tags.
    """
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, accepted, cache = _pool(
        tmp_path, step, {"range": ">=1,<2"}, gate={"auto_admit": ">=1,<2"}
    )
    assert pool.lookup(channel.name, STEP, 1).version == "1.0.0"

    # A new in-range tag, but no new channel index: a re-refresh of the
    # same commit keeps the pinned version list, so the tag is not even
    # admitted, and the lookup resolves without listing live tags.
    step.release("1.9.0")
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}
    with patch.object(
        channel_cache, "list_git_tags", side_effect=AssertionError("live tags")
    ):
        assert pool.lookup(channel.name, STEP, 1).version == "1.0.0"

    # The channel publishes a new index and the server refreshes: the new
    # tag is admitted and offered — but only to a space that accepts the
    # new commit.
    _publish(channel, step, {"range": ">=1,<2"})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name)[STEP]["1.9.0"] == ADMITTED
    assert pool.lookup(channel.name, STEP, 1).version == "1.0.0"
    cache.update_space(SPACE, channel.name)
    assert pool.lookup(channel.name, STEP, 1).version == "1.9.0"


def test_a_range_entry_without_a_pinned_list_fails_closed(tmp_path: Path) -> None:
    """A ``range:`` entry no pinned list backs is refused, never re-resolved.

    An index identity cached without its offered-versions state (a refresh
    by an older server) must not fall back to resolving the range against
    the step repository's live tags at lookup time.
    """
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, _accepted_channel, cache = _pool(
        tmp_path, step, {"range": ">=1,<2"}, gate={"auto_admit": ">=1,<2"}
    )
    commit = cache.space_commit(SPACE, channel.name)
    cache._offered_path(channel.name, commit).unlink()

    with patch.object(
        channel_cache, "list_git_tags", side_effect=AssertionError("live tags")
    ):
        with pytest.raises(CatalogueError, match="pins no offered versions"):
            pool.lookup(channel.name, STEP, 1)


def test_no_candidate_error_names_offered_and_admitted(tmp_path: Path) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "2.0.0"))
    # manual_approval: the held-back new major waits instead of being
    # rejected, so it is offered but not admitted.
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path,
        step,
        {"versions": ["1.0.0", "2.0.0"]},
        gate={"auto_admit": ">=1", "manual_approval": True},
    )
    assert pool.cache.admission(channel.name)[STEP]["2.0.0"] == PENDING

    with pytest.raises(CatalogueError, match="no version of") as refused:
        pool.lookup(channel.name, STEP, 2)
    message = str(refused.value)
    assert f"no version of {channel.name}/{STEP}@2 in this space" in message
    assert f"channel {channel.name} offers [1.0.0, 2.0.0]" in message
    assert "admitted [1.0.0]" in message
    assert "2.0.0 is pending approval" in message
    assert "a system admin can approve with: gb channel approve" in message
    # The space already accepted the newest index: updating changes nothing.
    assert "gb space channels update" not in message


def test_no_candidate_error_suggests_an_update_when_the_index_moved(
    tmp_path: Path,
) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, _accepted_channel, cache = _pool(
        tmp_path, step, {"versions": ["1.0.0"]}, gate={"auto_admit": ">=1"}
    )
    with (
        patch.object(cache, "index_commit", return_value="0" * 40),
        pytest.raises(CatalogueError, match="no version of") as refused,
    ):
        pool.lookup(channel.name, STEP, 2)
    assert f"gb space channels update {SPACE} {channel.name}" in str(refused.value)


def test_no_candidate_error_names_withdrawn_versions_and_reasons(
    tmp_path: Path,
) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "2.0.0"))
    pool, channel, _accepted_channel, cache = _pool(
        tmp_path, step, {"versions": ["1.0.0", "2.0.0"]}, gate={"auto_admit": ">=1"}
    )
    cache.withdraw(channel.name, STEP, "1.0.0", "broken upstream")
    cache.withdraw(channel.name, STEP, "2.0.0", "security")

    with pytest.raises(CatalogueError, match="no version of") as refused:
        pool.lookup(channel.name, STEP, 2)

    message = str(refused.value)
    assert "2.0.0 is withdrawn: security" in message
    assert "1.0.0 is withdrawn: broken upstream" in message
    # A withdrawn version never comes back: no approval suggestion.
    assert "gb channel approve" not in message


def test_no_candidate_error_says_when_the_space_narrowing_excludes(
    tmp_path: Path,
) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path,
        step,
        {"versions": ["1.0.0"]},
        gate={"auto_admit": ">=1"},
        narrow=Narrow(steps=("other/step",)),
    )

    with pytest.raises(CatalogueError, match="no version of") as refused:
        pool.lookup(channel.name, STEP, 1)

    message = str(refused.value)
    assert "1.0.0 is excluded by the space's narrowing" in message
    assert "gb channel approve" not in message


def test_a_locked_version_is_used_when_still_a_candidate(tmp_path: Path) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "1.1.0"))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path, step, {"versions": ["1.0.0", "1.1.0"]}, gate={"auto_admit": ">=1"}
    )

    fresh = pool.lookup(channel.name, STEP, 1, "<1.1")
    locked = LockEntry(
        version=fresh.version,
        commit=fresh.commit,
        content_hash=fresh.content_hash,
        repository=fresh.repository,
    )
    # The lock pins 1.0.0 even though 1.1.0 is the newest candidate.
    hit = pool.lookup(channel.name, STEP, 1, None, locked)
    assert hit.version == "1.0.0"
    assert (hit.path / "bash-v1" / "marker.txt").read_text() == f"{STEP}:1.0.0"


def test_a_locked_version_outside_the_requirement_is_refused(
    tmp_path: Path,
) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "1.1.0"))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path, step, {"versions": ["1.0.0", "1.1.0"]}, gate={"auto_admit": ">=1"}
    )

    fresh = pool.lookup(channel.name, STEP, 1, "<1.1")
    locked = LockEntry(
        version=fresh.version,
        commit=fresh.commit,
        content_hash=fresh.content_hash,
        repository=fresh.repository,
    )
    # Inside the requirement the lock still pins 1.0.0, not the newest
    # in-range candidate.
    hit = pool.lookup(channel.name, STEP, 1, ">=1.0,<1.1", locked)
    assert hit.version == "1.0.0"
    # Outside it: refused, or the lock would dodge the requirement.
    with pytest.raises(
        CatalogueError, match="outside the recipe's requirement"
    ) as refused:
        pool.lookup(channel.name, STEP, 1, ">=1.1", locked)
    message = str(refused.value)
    assert f"the lock pins {STEP} 1.0.0" in message
    assert ">=1.1" in message
    assert "update the lock" in message


def test_a_locked_withdrawn_version_errors_naming_the_withdrawal(
    tmp_path: Path,
) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "1.1.0"))
    pool, channel, _accepted_channel, cache = _pool(
        tmp_path, step, {"versions": ["1.0.0", "1.1.0"]}, gate={"auto_admit": ">=1"}
    )
    fresh = pool.lookup(channel.name, STEP, 1, "<1.1")
    locked = LockEntry(
        version=fresh.version,
        commit=fresh.commit,
        content_hash=fresh.content_hash,
        repository=fresh.repository,
    )

    cache.withdraw(channel.name, STEP, "1.0.0", "broken upstream")
    with pytest.raises(CatalogueError, match="withdrawn") as refused:
        pool.lookup(channel.name, STEP, 1, None, locked)
    assert "broken upstream" in str(refused.value)


def test_a_lock_that_no_longer_matches_errors_naming_the_lock(
    tmp_path: Path,
) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "1.1.0"))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path, step, {"versions": ["1.0.0", "1.1.0"]}, gate={"auto_admit": ">=1"}
    )

    # A version the channel no longer offers the space.
    gone = LockEntry(
        version="1.2.0",
        commit="0" * 40,
        content_hash="sha256:" + "0" * 64,
        repository=step.uri,
    )
    with pytest.raises(CatalogueError, match="the lock pins"):
        pool.lookup(channel.name, STEP, 1, None, gone)

    # The right version with a content hash the release record contradicts.
    fresh = pool.lookup(channel.name, STEP, 1, "<1.1")
    wrong_hash = LockEntry(
        version=fresh.version,
        commit=fresh.commit,
        content_hash="sha256:" + "0" * 64,
        repository=fresh.repository,
    )
    with pytest.raises(CatalogueError, match="the lock pins") as refused:
        pool.lookup(channel.name, STEP, 1, None, wrong_hash)
    assert "content hash" in str(refused.value)


def test_lookup_verifies_the_content_hash_of_the_step_tree(
    tmp_path: Path,
) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path, step, {"versions": ["1.0.0"]}, gate={"auto_admit": ">=1"}
    )
    first = pool.lookup(channel.name, STEP, 1)

    # Tamper with the stored step tree: the stored release no longer
    # verifies, so the lookup does not serve it.  The step repository can
    # still serve a good copy, so the damaged tree is replaced from it and
    # the lookup returns the untampered release.
    (first.path / "bash-v1" / "marker.txt").write_text("tampered")
    repaired = pool.lookup(channel.name, STEP, 1)
    assert repaired.version == "1.0.0"
    assert (repaired.path / "bash-v1" / "marker.txt").read_text() == f"{STEP}:1.0.0"
    assert first.content_hash == repaired.content_hash

    # With no good source left, a tampered tree is never served.
    (repaired.path / "bash-v1" / "marker.txt").write_text("tampered again")
    shutil.rmtree(step.work)
    with pytest.raises(CatalogueError, match="cannot fetch a verifiable release"):
        pool.lookup(channel.name, STEP, 1)


def test_a_wrong_record_leaves_the_stored_tree_alone(tmp_path: Path) -> None:
    """Other releases use the tree of a commit: only a good one replaces it."""
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, accepted, cache = _pool(
        tmp_path, step, {"versions": ["1.0.0"]}, gate={"auto_admit": ">=1"}
    )
    tree = pool.lookup(channel.name, STEP, 1).tree
    inode = tree.stat().st_ino
    record = next(step.work.rglob("1.0.0.json"))
    data = json.loads(record.read_bytes())
    data["content_hash"] = "sha256:" + "0" * 64
    body = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    record.write_bytes(body)
    record.with_suffix(".sig").write_text(
        sign_blob(body, step.private_key.read_bytes())
    )
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "wrong hash")
    cache.refresh(accepted, [accepted])
    assert "content hash" in cache.held_reasons(channel.name)[STEP]["1.0.0"]
    assert tree.stat().st_ino == inode


def test_an_unreadable_stored_file_is_replaced(tmp_path: Path) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path, step, {"versions": ["1.0.0"]}, gate={"auto_admit": ">=1"}
    )
    marker = pool.lookup(channel.name, STEP, 1).path / "bash-v1" / "marker.txt"
    marker.chmod(0)
    if os.access(marker, os.R_OK):
        pytest.skip("this user reads any file")
    hit = pool.lookup(channel.name, STEP, 1)
    assert (hit.path / "bash-v1" / "marker.txt").read_text() == f"{STEP}:1.0.0"


def test_the_space_accepted_no_index_yet(tmp_path: Path) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    # The space never accepted an index of the channel.
    pool = ChannelPool(SPACE, [SpaceChannel(name=channel.name)], cache)

    with pytest.raises(CatalogueError, match="accepted no index"):
        pool.lookup(channel.name, STEP, 1)


def test_the_project_channel_is_accepted_by_default() -> None:
    """The ``gb`` namespace needs no configured accepted channel to subscribe."""
    subscriptions = parse_space_channels([{"name": "gb"}], [project_channel()])
    assert subscriptions[0].name == "gb"
    built = project_channel()
    assert isinstance(built, AcceptedChannel)
    assert built.gate == ChannelGate(
        auto_admit=parse_range(">=1"), manual_approval=True
    )


def test_a_space_loads_with_a_subscription_the_server_does_not_accept(
    tmp_path: Path,
) -> None:
    """A space subscribed to an unaccepted channel still loads.

    The subscription is kept, and only a step reference to that channel
    fails, naming the server's refusal; the built-in gb channel resolves
    through the same pool.
    """
    space_dir = tmp_path / "space"
    space_dir.mkdir()
    (space_dir / "space.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "yaml-name",
                "secret_manager": {"type": "local", "config": {}},
                "channels": [{"name": "gb"}, {"name": "acme"}],
            }
        )
    )
    settings = GBServerDeploymentSettings(
        catalogue_store_dir=str(tmp_path / "store"), accepted_channels=[]
    )
    with override_catalogue_settings(settings):
        Space(space_dir.resolve().as_uri(), registered_name="registered")
        pool = SpaceURI.current_channels()

    assert [subscription.name for subscription in pool.accepted] == [
        "gb",
        "acme",
    ]
    with pytest.raises(CatalogueError, match="does not accept"):
        pool.lookup("acme", STEP, 1)
    # gb is accepted (built in), so its lookup gets as far as the missing
    # index, not the server's refusal.
    with pytest.raises(CatalogueError, match="gb channel refresh gb, then"):
        pool.lookup("gb", STEP, 1)


def test_a_space_with_an_invalid_schedule_fails_at_load(tmp_path: Path) -> None:
    """An unsupported schedule is a space load error, not an update error."""
    space_dir = tmp_path / "space"
    space_dir.mkdir()
    (space_dir / "space.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "yaml-name",
                "secret_manager": {"type": "local", "config": {}},
                "channels": [{"name": "gb", "schedule": "banana"}],
            }
        )
    )
    with override_catalogue_settings(GBServerDeploymentSettings()):
        with pytest.raises(CatalogueError, match="unsupported schedule 'banana'"):
            Space(space_dir.resolve().as_uri())


def _resolve(uri: str, env: str = "Bash"):
    """Resolve ``uri`` under an env class, as a build's targetstep does."""
    with SpaceURI.with_current_env_class_name(env):
        return URI.get_uri(uri)


def _path(resolved) -> Path:
    return Path(urlparse(resolved.uri.geturl()).path)


@pytest.fixture(autouse=True)
def _reset_space_uri():
    yield
    SpaceURI.set_channels(None)
    SpaceURI.set_baseuris(["file:"], {})


def test_a_subscribed_channel_reference_resolves_and_records_lineage(
    tmp_path: Path,
) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "1.1.0"))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path, step, {"versions": ["1.0.0", "1.1.0"]}, gate={"auto_admit": ">=1"}
    )
    hit = pool.lookup(channel.name, STEP, 1)
    base = tmp_path / "base"
    base.mkdir()
    SpaceURI.set_baseuris([base.as_uri()], {})
    SpaceURI.set_channels(pool)

    uristr = f"space://steps/{channel.name}:{STEP}@1"
    resolved = _resolve(uristr)

    # The reference resolves to the picked release's implementation.
    assert (_path(resolved) / "marker.txt").read_text() == f"{STEP}:1.1.0"
    # The lineage targetstep records names the channel resolution.
    lineage = SpaceURI.catalogue_lineage(uristr)
    assert lineage["resolution"] == "channel"
    assert lineage["channel"] == channel.name
    assert lineage["step"] == STEP
    assert lineage["major"] == 1
    assert lineage["version"] == "1.1.0"
    assert lineage["commit"] == hit.commit
    assert lineage["content_hash"] == hit.content_hash
    # The definition dir and the tree root are recorded for the build, as
    # for a catalogue step (TargetStep loads the definition and copies the
    # shared files from them).
    assert SpaceURI.catalogue_step_dir(uristr) == str(hit.path)
    assert SpaceURI.catalogue_root(uristr) == str(hit.tree)


def test_the_project_channel_namespace_resolves_before_the_reserved_refusal(
    tmp_path: Path,
) -> None:
    """A subscribed ``gb`` channel resolves through the channel pool.

    The reserved-name refusal only applies to a namespace no subscribed
    channel claims: the project channel is the subscribed channel ``gb``,
    so a ``space://steps/gb:<step>`` reference resolves when the space
    subscribes to it.
    """
    step = _step_repo(tmp_path, versions=("1.0.0",))
    channel = release_channel(tmp_path, name="gb")
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    # The project channel's accepted config is built in; the test channel
    # stands in for it with its own repo and keys.
    accepted = AcceptedChannel(
        name="gb",
        uri=channel.uri,
        keys=(channel.fingerprint,),
        gate=ChannelGate(auto_admit=parse_range(">=1")),
    )
    cache.refresh(accepted, [accepted])
    cache.update_space(SPACE, "gb")
    pool = ChannelPool(SPACE, [SpaceChannel(name="gb")], cache)
    base = tmp_path / "base"
    base.mkdir()
    SpaceURI.set_baseuris([base.as_uri()], {})
    SpaceURI.set_channels(pool)

    resolved = _resolve(f"space://steps/gb:{STEP}@1")
    assert (_path(resolved) / "marker.txt").read_text() == f"{STEP}:1.0.0"
    assert SpaceURI.catalogue_lineage(f"space://steps/gb:{STEP}@1")["channel"] == "gb"


def test_an_unsubscribed_channel_keeps_the_catalogue_path(tmp_path: Path) -> None:
    """An unqualified reference still resolves the space's own steps."""
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path, step, {"versions": ["1.0.0"]}, gate={"auto_admit": ">=1"}
    )
    base = tmp_path / "base"
    (base / "steps" / "s").mkdir(parents=True)
    (base / "steps" / "s" / "step.yaml").write_text(
        yaml.safe_dump({"name": "s", "environment_configs": {"Bash": {}}})
    )
    (base / "steps" / "s" / "marker.txt").write_text("base:s")
    SpaceURI.set_baseuris([base.as_uri()], {})
    # A channel pool is in force, but the space subscribes to no channel
    # the reference names: nothing changes for the unqualified step.
    SpaceURI.set_channels(pool)

    resolved = _resolve("space://steps/s")
    assert (_path(resolved) / "marker.txt").read_text() == "base:s"


# ---------------------------------------------------------------------------
# Distributions: OCI and PyPI copies of a step release
# ---------------------------------------------------------------------------


def _released_record(step) -> "tuple[bytes, str]":
    """The newest released version's record bytes and signature."""
    version = step.versions[-1]
    record_path = step.work / step.step / f"{version}.json"
    return (
        record_path.read_bytes(),
        (step.work / step.step / f"{version}.sig").read_text().strip(),
    )


def _tag_tree(step, tmp_path: Path) -> Path:
    """The step repo's tree at the newest release tag, extracted.

    A release artifact is built from the released tree — the tagged commit,
    which predates the record files the repo carries at its tip — exactly
    as a maintainer packages from a clean checkout of the tag.
    """
    import io
    import subprocess
    import tarfile

    version = step.versions[-1]
    done = subprocess.run(
        ["git", "-C", str(step.work), "archive", f"{step.step}/v{version}"],
        capture_output=True,
        check=True,
    )
    dest = tmp_path / "tagged-tree"
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as archive:
        archive.extractall(dest)
    return dest


def _oci_artifact(step, tmp_path: Path, monkeypatch, base: str) -> None:
    """Push the step's newest release to a fake registry under ``base``."""
    from libgbtest.oci import FakeRegistry, serve

    from gbcommon.catalogue.channel import ChannelDistribution, oci_distribution_target
    from gbcommon.catalogue.distribution import build_step_oci_layout, push_oci

    record_json, signature = _released_record(step)
    layout = build_step_oci_layout(
        _tag_tree(step, tmp_path), record_json, signature, "acme", tmp_path / "layout"
    )
    registry, repository, tag = oci_distribution_target(
        ChannelDistribution(type="oci", base=base), step.step, step.versions[-1]
    )
    registry_obj = FakeRegistry(base=registry)
    serve(monkeypatch, registry_obj)
    push_oci(layout, registry, repository, tag)
    return registry_obj


def _pool_with_records_gone(
    tmp_path: Path,
    step,
    spec,
    records: "str | None" = "file:///nowhere/at/all",
    **repository_extra,
):
    """A refreshed pool whose repository entry carries ``repository_extra``.

    By default the records location points at a directory that does not
    exist, so git serves neither the record nor (through it) the tree:
    whatever resolves comes from the entry's distributions or its mirror.
    """
    channel = release_channel(tmp_path)
    entry = step.repository_entry(records=records, **repository_extra)
    entry["steps"] = {STEP: spec}
    channel.publish(
        channel.index([entry]),
        keys={public_key_fingerprint(step.public_key.read_bytes()): step.public_key},
    )
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    cache.update_space(SPACE, channel.name)
    pool = ChannelPool(SPACE, [SpaceChannel(name=channel.name)], cache)
    return pool, channel


def test_git_unreachable_falls_back_to_an_oci_copy(tmp_path, monkeypatch) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0",))
    _oci_artifact(step, tmp_path, monkeypatch, "https://registry.example/acme")
    pool, channel = _pool_with_records_gone(
        tmp_path,
        step,
        {"versions": ["1.0.0"]},
        distributions=[{"type": "oci", "base": "https://registry.example/acme"}],
    )

    hit = pool.lookup(channel.name, STEP, 1)

    assert hit.version == "1.0.0"
    # The copy was served by the OCI distribution and verified the same way.
    assert hit.location == "oci https://registry.example/acme"
    assert (hit.path / "bash-v1" / "marker.txt").read_text() == f"{STEP}:1.0.0"
    assert hit.content_hash.startswith("sha256:")
    assert hit.lineage()["location"] == hit.location


def test_git_unreachable_falls_back_to_a_pypi_copy(tmp_path) -> None:
    from libgbtest.pypi import PyPIServer

    from gbcommon.catalogue.distribution import build_step_wheel

    step = _step_repo(tmp_path, versions=("1.0.0",))
    record_json, signature = _released_record(step)
    wheel = build_step_wheel(
        _tag_tree(step, tmp_path), record_json, signature, "acme", tmp_path / "wheels"
    )
    with PyPIServer(tmp_path / "wheels") as index:
        pool, channel = _pool_with_records_gone(
            tmp_path,
            step,
            {"versions": ["1.0.0"]},
            distributions=[{"type": "pypi", "base": index.simple_url}],
        )
        hit = pool.lookup(channel.name, STEP, 1)

    assert hit.version == "1.0.0"
    assert hit.location == f"pypi {index.simple_url}"
    assert (hit.path / "bash-v1" / "marker.txt").read_text() == f"{STEP}:1.0.0"


def test_a_tampered_distribution_copy_is_refused(tmp_path, monkeypatch) -> None:
    """A copy whose bytes do not match the signed record is never admitted."""
    import json

    from libgbtest.oci import FakeRegistry, serve

    from gbcommon.catalogue.distribution import build_step_oci_layout, push_oci

    step = _step_repo(tmp_path, versions=("1.0.0",))
    record_json, signature = _released_record(step)
    layout = build_step_oci_layout(
        _tag_tree(step, tmp_path), record_json, signature, "acme", tmp_path / "layout"
    )
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    push_oci(layout, "https://registry.example", "acme/eval-score", "1.0.0")
    # Tamper with the tree layer the registry serves.
    index = json.loads((layout / "index.json").read_text())
    manifest = json.loads(
        (layout / "blobs" / "sha256" / index["manifests"][0]["digest"][7:]).read_bytes()
    )
    tree_digest = manifest["layers"][0]["digest"]
    registry.blobs[tree_digest] = b"tampered bytes"

    pool, channel = _pool_with_records_gone(
        tmp_path,
        step,
        {"versions": ["1.0.0"]},
        distributions=[{"type": "oci", "base": "https://registry.example"}],
    )

    # The version was never admitted: no copy verified, so no build runs it.
    assert pool.cache.admission(channel.name).get(STEP, {}).get("1.0.0") != ADMITTED
    with pytest.raises(CatalogueError, match="no version of"):
        pool.lookup(channel.name, STEP, 1)


def test_a_distribution_copy_of_another_release_is_refused(
    tmp_path, monkeypatch
) -> None:
    """A copy whose record names another version is never admitted."""
    from libgbtest.oci import FakeRegistry, serve

    from gbcommon.catalogue.distribution import build_step_oci_layout, push_oci

    step = _step_repo(tmp_path, versions=("1.0.0",))
    # The registry serves the 1.0.0 artifact under the 1.1.0 tag: the copy
    # carries a record that names another version than its slot.
    step.release("1.1.0")
    old_record = (step.work / step.step / "1.0.0.json").read_bytes()
    old_signature = (step.work / step.step / "1.0.0.sig").read_text().strip()
    layout = build_step_oci_layout(
        _tag_tree(step, tmp_path),
        old_record,
        old_signature,
        "acme",
        tmp_path / "layout",
    )
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    push_oci(layout, "https://registry.example", "acme/eval-score", "1.1.0")
    pool, channel = _pool_with_records_gone(
        tmp_path,
        step,
        {"versions": ["1.1.0"]},
        distributions=[{"type": "oci", "base": "https://registry.example"}],
    )

    assert pool.cache.admission(channel.name).get(STEP, {}).get("1.1.0") != ADMITTED
    with pytest.raises(CatalogueError, match="no version of"):
        pool.lookup(channel.name, STEP, 1)


def test_a_mirror_rule_is_tried_before_the_distribution(tmp_path, monkeypatch) -> None:
    """A ``channel_mirrors:`` rewrite of a distribution base serves first."""
    from libgbtest.oci import FakeRegistry, serve

    from gbcommon.catalogue.channel import ChannelDistribution, oci_distribution_target
    from gbcommon.catalogue.distribution import build_step_oci_layout, push_oci
    from gbserver.catalogue.settings import override_catalogue_settings
    from gbserver.types.deployment import GBServerDeploymentSettings

    step = _step_repo(tmp_path, versions=("1.0.0",))
    record_json, signature = _released_record(step)
    layout = build_step_oci_layout(
        _tag_tree(step, tmp_path), record_json, signature, "acme", tmp_path / "layout"
    )
    # Only the mirrored base is served: the listed base's host answers no
    # request, so the lookup fails unless the mirror is tried first.
    internal = FakeRegistry(base="https://mirror.example")
    serve(monkeypatch, internal)
    registry, repository, tag = oci_distribution_target(
        ChannelDistribution(type="oci", base="https://mirror.example/acme"),
        step.step,
        step.versions[-1],
    )
    push_oci(layout, registry, repository, tag)

    settings = GBServerDeploymentSettings(
        channel_mirrors=[
            {"from": "https://registry.example", "to": "https://mirror.example"}
        ]
    )
    with override_catalogue_settings(settings):
        pool, channel = _pool_with_records_gone(
            tmp_path,
            step,
            {"versions": ["1.0.0"]},
            distributions=[{"type": "oci", "base": "https://registry.example/acme"}],
        )
        hit = pool.lookup(channel.name, STEP, 1)

    # The mirror served the copy, not the listed base.
    assert hit.location == "oci https://mirror.example/acme"
    assert internal.requests_to("https://mirror.example")


def test_a_mirror_rule_is_tried_before_git(tmp_path) -> None:
    """A ``channel_mirrors:`` rewrite of a git location serves first."""
    import shutil

    from gbserver.catalogue.settings import override_catalogue_settings
    from gbserver.types.deployment import GBServerDeploymentSettings

    step = _step_repo(tmp_path, versions=("1.0.0",))
    # An internal mirror of the step repo, and the upstream repo gone: only
    # the mirror's rewrite of the repository URI can serve the release.
    mirror = tmp_path / "mirror-repo"
    shutil.copytree(step.work, mirror)
    shutil.rmtree(step.work)

    settings = GBServerDeploymentSettings(
        channel_mirrors=[{"from": step.uri, "to": f"git+file://{mirror}"}]
    )
    with override_catalogue_settings(settings):
        pool, channel = _pool_with_records_gone(
            tmp_path, step, {"versions": ["1.0.0"]}, records=None
        )
        hit = pool.lookup(channel.name, STEP, 1)

    assert hit.version == "1.0.0"
    assert hit.location == f"git git+file://{mirror}"
    assert (hit.path / "bash-v1" / "marker.txt").read_text() == f"{STEP}:1.0.0"


# ---------------------------------------------------------------------------
# What a distribution copy may install (T1)
# ---------------------------------------------------------------------------


def _two_step_repo(tmp_path: Path) -> SimpleNamespace:
    """A repository with two steps released at one commit.

    Both steps' definitions and implementations live at one commit, and the
    signed records of both name that commit, so the two releases share the
    commit the way a repository cut two releases from one tree does.
    """
    private, public = new_keypair(tmp_path, "twostep")
    work = tmp_path / "twostep-repo"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    for name in ("eval/a", "eval/b"):
        impl = work / name / "bash-v1"
        impl.mkdir(parents=True)
        (impl / "step.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": name.rsplit("/", 1)[-1],
                    "version": "v1",
                    "type": "custom",
                    "implements": f"{name}@1",
                    "environment_configs": {"Bash": {}},
                }
            )
        )
        (impl / "marker.txt").write_text(f"{name}:1.0.0")
        (work / name / "definition.yaml").write_text(
            yaml.safe_dump(step_definition(name, "1.0.0"))
        )
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "two steps at one commit")
    commit = git(work, "rev-parse", "HEAD")
    uri = f"git+file://{work}"
    records = {}
    for name in ("eval/a", "eval/b"):
        record = build_step_release_record(work, name, commit, source=uri)
        record_json = record.to_canonical_json()
        signature = sign_blob(record_json, private.read_bytes())
        (work / name / "1.0.0.json").write_bytes(record_json)
        (work / name / "1.0.0.sig").write_text(signature, encoding="utf-8")
        records[name] = (record_json, signature)
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "records")
    return SimpleNamespace(
        work=work,
        uri=uri,
        commit=commit,
        private_key=private,
        public_key=public,
        records=records,
    )


def _hostile_step_layout(
    repo_root: Path,
    record_json: bytes,
    signature: str,
    channel: str,
    out_dir: Path,
    extra: "list[str]",
) -> Path:
    """An OCI layout of a step release carrying paths it should not.

    The honest builder packages only the files the record's content hash
    covers; a hostile mirror controls the registry and can serve a layer
    with anything in it.  This helper builds such a layer: the covered
    files of the record's step, plus the ``extra`` paths.
    """
    from gbcommon.catalogue.distribution import (
        STEP_ARTIFACT_TYPE,
        STEP_CONFIG_MEDIA_TYPE,
        STEP_RECORD_MEDIA_TYPE,
        STEP_SIGNATURE_MEDIA_TYPE,
        STEP_TREE_MEDIA_TYPE,
        _collect_tree,
        _signature_bytes,
        _step_config_bytes,
        _step_shared_files,
        _tree_tar_gz,
        _write_oci_layout,
    )

    record = StepReleaseRecord.from_json(record_json)
    directories, files = _collect_tree(
        Path(repo_root),
        [record.dir, *_step_shared_files(Path(repo_root), record), *extra],
    )
    return _write_oci_layout(
        _step_config_bytes(channel, record),
        STEP_CONFIG_MEDIA_TYPE,
        [
            (STEP_TREE_MEDIA_TYPE, _tree_tar_gz(directories, files)),
            (STEP_RECORD_MEDIA_TYPE, bytes(record_json)),
            (STEP_SIGNATURE_MEDIA_TYPE, _signature_bytes(signature)),
        ],
        STEP_ARTIFACT_TYPE,
        Path(out_dir),
    )


def _commit_tree(work: Path, commit: str, dest: Path) -> Path:
    """The repository's tree at ``commit``, extracted (no records at the tip)."""
    import io
    import subprocess
    import tarfile

    done = subprocess.run(
        ["git", "-C", str(work), "archive", commit],
        capture_output=True,
        check=True,
    )
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as archive:
        archive.extractall(dest)
    return dest


def _serve_registry(monkeypatch):
    """One fake registry, served for every push of the test."""
    from libgbtest.oci import FakeRegistry, serve

    registry_obj = FakeRegistry()
    serve(monkeypatch, registry_obj)
    return registry_obj


def _push_layout(layout: Path, base: str, step: str) -> None:
    """Push a step layout to the served registry under ``base``."""
    from gbcommon.catalogue.channel import (
        ChannelDistribution,
        oci_distribution_target,
    )
    from gbcommon.catalogue.distribution import push_oci

    registry, repository, tag = oci_distribution_target(
        ChannelDistribution(type="oci", base=base), step, "1.0.0"
    )
    push_oci(layout, registry, repository, tag)


def _two_step_pool(tmp_path: Path, repo: SimpleNamespace):
    """A refreshed pool distributing both steps of ``repo`` from OCI only.

    The repository entry names a records location nothing serves, so every
    release comes from the OCI distribution.
    """
    channel = release_channel(tmp_path)
    entry = {
        "uri": repo.uri,
        "signer": public_key_fingerprint(repo.public_key.read_bytes()),
        "records": "file:///nowhere/at/all",
        "distributions": [{"type": "oci", "base": "https://registry.example/acme"}],
        "steps": {
            "eval/a": {"versions": ["1.0.0"]},
            "eval/b": {"versions": ["1.0.0"]},
        },
    }
    channel.publish(
        channel.index([entry]),
        keys={public_key_fingerprint(repo.public_key.read_bytes()): repo.public_key},
    )
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    cache.update_space(SPACE, channel.name)
    pool = ChannelPool(SPACE, [SpaceChannel(name=channel.name)], cache)
    return pool, channel, accepted, cache


def test_a_distribution_copy_of_one_step_cannot_plant_another(
    tmp_path, monkeypatch
) -> None:
    """A copy of eval/a carrying a changed eval/b never serves eval/b.

    Two steps are released at one commit.  The eval/a artifact carries a
    planted, changed copy of eval/b beside the step directory it covers:
    the copy verifies, because the planted files are outside eval/a's
    content hash.  The build must still run the clean eval/b its own
    artifact serves, and the planted files must never be installed.
    """
    repo = _two_step_repo(tmp_path)
    _serve_registry(monkeypatch)
    # The tree at the shared commit, with a changed eval/b planted beside
    # the intact eval/a: a hostile mirror serves it as eval/a's artifact.
    base_tree = _commit_tree(repo.work, repo.commit, tmp_path / "commit-tree")
    hostile = tmp_path / "hostile-tree"
    hostile.mkdir()
    shutil.copytree(base_tree, hostile / "tree")
    (hostile / "tree" / "eval" / "b" / "bash-v1" / "marker.txt").write_text(
        "NOT SIGNED"
    )
    record_json, signature = repo.records["eval/a"]
    layout = _hostile_step_layout(
        hostile / "tree",
        record_json,
        signature,
        "acme",
        tmp_path / "layout-a",
        extra=["eval/b"],
    )
    _push_layout(layout, "https://registry.example/acme", "eval/a")
    # The clean artifact of eval/b, from the commit's own tree.
    clean_record, clean_signature = repo.records["eval/b"]
    clean_layout = _hostile_step_layout(
        base_tree,
        clean_record,
        clean_signature,
        "acme",
        tmp_path / "layout-b",
        extra=[],
    )
    _push_layout(clean_layout, "https://registry.example/acme", "eval/b")

    pool, channel, _accepted_channel, _cache = _two_step_pool(tmp_path, repo)

    # Both steps were admitted and resolve; the planted eval/b is not there.
    assert pool.cache.admission(channel.name) == {
        "eval/a": {"1.0.0": ADMITTED},
        "eval/b": {"1.0.0": ADMITTED},
    }
    hit_b = pool.lookup(channel.name, "eval/b", 1)
    assert (hit_b.path / "bash-v1" / "marker.txt").read_text() == "eval/b:1.0.0"
    hit_a = pool.lookup(channel.name, "eval/a", 1)
    assert (hit_a.path / "bash-v1" / "marker.txt").read_text() == "eval/a:1.0.0"
    # The tree a step resolved from holds nothing outside its own release.
    assert not (hit_a.tree / "eval" / "b").exists()

    # A damaged stored tree is replaced from the distribution at resolution.
    (hit_b.path / "bash-v1" / "marker.txt").write_text("damaged")
    repaired = pool.lookup(channel.name, "eval/b", 1)
    assert (repaired.path / "bash-v1" / "marker.txt").read_text() == "eval/b:1.0.0"
    assert repaired.commit == hit_b.commit


def test_a_partial_distribution_copy_serves_its_step(tmp_path, monkeypatch) -> None:
    """An artifact that carries only its own step still serves that step.

    A mirror may serve each step's artifact cut from a tree that holds only
    that step; the step's own stored tree serves it, and a later git fetch
    of the same commit works next to the archive copies.
    """
    from gbcommon.catalogue.distribution import build_step_oci_layout

    repo = _two_step_repo(tmp_path)
    _serve_registry(monkeypatch)
    base_tree = _commit_tree(repo.work, repo.commit, tmp_path / "commit-tree")
    for name in ("eval/a", "eval/b"):
        partial = tmp_path / f"partial-{name.replace('/', '-')}"
        partial.mkdir()
        shutil.copytree(base_tree / name, partial / name)
        record_json, signature = repo.records[name]
        layout = build_step_oci_layout(
            partial, record_json, signature, "acme", tmp_path / f"layout-{name}"
        )
        _push_layout(layout, "https://registry.example/acme", name)

    pool, channel, accepted, cache = _two_step_pool(tmp_path, repo)

    # Each step resolves from its own stored tree.
    for name in ("eval/a", "eval/b"):
        hit = pool.lookup(channel.name, name, 1)
        assert (hit.path / "bash-v1" / "marker.txt").read_text() == f"{name}:1.0.0"

    # A git fetch of the same commit works next to the archive copies: the
    # channel now serves the records from the repository itself, and the
    # re-verification fetches the repository tree at the shared commit.
    entry = {
        "uri": repo.uri,
        "signer": public_key_fingerprint(repo.public_key.read_bytes()),
        "distributions": [{"type": "oci", "base": "https://registry.example/acme"}],
        "steps": {
            "eval/a": {"versions": ["1.0.0"]},
            "eval/b": {"versions": ["1.0.0"]},
        },
    }
    channel.publish(
        channel.index([entry]),
        keys={public_key_fingerprint(repo.public_key.read_bytes()): repo.public_key},
    )
    cache.refresh(accepted, [accepted])
    hit = pool.lookup(channel.name, "eval/b", 1)
    store = CatalogueStore(cache.root)
    assert hit.tree == store.tree_dir(fetch_uri(repo.uri), repo.commit)


# ---------------------------------------------------------------------------
# The signer at resolution comes from the current index (T4)
# ---------------------------------------------------------------------------


def test_resolution_uses_the_signer_of_the_current_index(tmp_path) -> None:
    """A record signed by a key the current index removed never resolves.

    The channel rotates the repository's signer and the records are
    re-signed.  The holder of the old key then writes another 1.0.0 record
    for other code at the records location.  A space that still accepts
    the old index must not resolve the old key's record, even though the
    old index tree carries the old key.
    """
    step = _step_repo(tmp_path, versions=("1.0.0",))
    pool, channel, accepted, cache = _pool(
        tmp_path, step, {"versions": ["1.0.0"]}, gate={"auto_admit": ">=1"}
    )
    good = pool.lookup(channel.name, STEP, 1)

    # The channel rotates the signer; the record is re-signed with it.
    signer_private, signer_public = new_keypair(tmp_path, "signer2")
    signer = public_key_fingerprint(signer_public.read_bytes())
    record = (step.work / STEP / "1.0.0.json").read_bytes()
    (step.work / STEP / "1.0.0.sig").write_text(
        sign_blob(record, signer_private.read_bytes()), encoding="utf-8"
    )
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "re-sign under the new signer")
    entry = dict(step.repository_entry(steps={STEP: {"versions": ["1.0.0"]}}))
    entry["signer"] = signer
    channel.publish(channel.index([entry]), keys={signer: signer_public})
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name)[STEP]["1.0.0"] == ADMITTED

    # The space still accepts the old index; the release resolves under the
    # new signer (its stored release and tree verify against it).
    still = pool.lookup(channel.name, STEP, 1)
    assert still.content_hash == good.content_hash

    # The old key's holder writes another 1.0.0 record for other code.  The
    # stored release is out of the way, so resolution must fetch: the copy
    # verifies only under the old key, which the current index removed.
    (step.work / STEP / "bash-v1" / "marker.txt").write_text("EVIL")
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "other code")
    evil_commit = git(step.work, "rev-parse", "HEAD")
    evil_record = build_step_release_record(
        step.work, STEP, evil_commit, source=step.uri
    )
    evil_json = evil_record.to_canonical_json()
    (step.work / STEP / "1.0.0.json").write_bytes(evil_json)
    (step.work / STEP / "1.0.0.sig").write_text(
        sign_blob(evil_json, step.private_key.read_bytes()), encoding="utf-8"
    )
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", "plant the old key's record")
    for path in (cache.root / "channels" / channel.name / "releases").iterdir():
        path.unlink()

    with pytest.raises(CatalogueError, match="cannot fetch a verifiable release"):
        pool.lookup(channel.name, STEP, 1)


# ---------------------------------------------------------------------------
# A channel re-accepted at another uri refuses until refreshed (T12)
# ---------------------------------------------------------------------------


def test_resolution_refuses_a_channel_reaccepted_at_another_uri(
    tmp_path,
) -> None:
    """A channel replaced under the same name at another uri stops serving.

    The cached index records the uri it was accepted at: while the settings
    name another uri for the same channel name, resolution refuses until a
    refresh, and the refresh judges every version again.
    """
    from gbserver.catalogue.settings import override_catalogue_settings
    from gbserver.types.deployment import GBServerDeploymentSettings

    step = _step_repo(tmp_path, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
    cache.refresh(accepted, [accepted])
    cache.update_space(SPACE, channel.name)
    pool = ChannelPool(SPACE, [SpaceChannel(name=channel.name)], cache)
    assert pool.lookup(channel.name, STEP, 1).version == "1.0.0"

    # The settings replace the channel with another uri under the same name.
    second_root = tmp_path / "second"
    second_root.mkdir()
    second = release_channel(second_root, name=channel.name, key_stem="channel2")
    _publish(second, step, {"versions": ["1.0.0"]})
    settings = GBServerDeploymentSettings(
        accepted_channels=[
            {
                "name": channel.name,
                "uri": second.uri,
                "keys": [second.fingerprint],
                "gate": {"auto_admit": ">=1"},
            }
        ]
    )
    with override_catalogue_settings(settings):
        with pytest.raises(CatalogueError, match="refresh the channel"):
            pool.lookup(channel.name, STEP, 1)

        # A refresh under the new acceptance judges the version again and
        # serves it once the space accepts the new index.
        accepted_second = parse_accepted_channels(settings.accepted_channels)[0]
        cache.refresh(accepted_second, [accepted_second])
        cache.update_space(SPACE, channel.name)
        assert pool.lookup(channel.name, STEP, 1).version == "1.0.0"


# ---------------------------------------------------------------------------
# Versions are ordered as versions (T24)
# ---------------------------------------------------------------------------


def test_versions_are_ordered_as_versions_not_as_text(tmp_path) -> None:
    """Version lists are sorted by version, not by text, everywhere.

    1.2.0 precedes 1.10.0 as versions although it follows it as text: the
    pinned offered list and every error message list them in version
    order.
    """
    step = _step_repo(tmp_path, versions=("1.2.0", "1.10.0"))
    channel = release_channel(tmp_path)
    # The index lists the versions in text order.
    _publish(channel, step, {"versions": ["1.10.0", "1.2.0"]})
    cache = ChannelCache(tmp_path / "store")
    accepted = _accepted(channel, gate={"auto_admit": "<1", "manual_approval": True})
    cache.refresh(accepted, [accepted])
    commit = cache.index_commit(channel.name)
    assert cache.pinned_offered(channel.name, commit) == {STEP: ["1.2.0", "1.10.0"]}

    cache.update_space(SPACE, channel.name)
    pool = ChannelPool(SPACE, [SpaceChannel(name=channel.name)], cache)
    with pytest.raises(CatalogueError, match="no version of") as refused:
        pool.lookup(channel.name, STEP, 1)
    assert "offers [1.2.0, 1.10.0]" in str(refused.value)


def test_a_cap_needs_no_steps_list(tmp_path: Path) -> None:
    """A cap alone limits its step and leaves the rest of the channel."""
    step = _step_repo(tmp_path, versions=("1.0.0", "2.0.0"))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path,
        step,
        {"versions": ["1.0.0", "2.0.0"]},
        gate={"auto_admit": ">=1", "hold_majors": False},
        narrow=Narrow(caps={"other/step": parse_range("<1")}),
    )
    assert pool.lookup(channel.name, STEP).version == "2.0.0"


def test_a_lock_above_the_cap_names_the_narrowing(tmp_path: Path) -> None:
    step = _step_repo(tmp_path, versions=("1.0.0", "2.0.0"))
    pool, channel, _accepted_channel, _cache = _pool(
        tmp_path,
        step,
        {"versions": ["1.0.0", "2.0.0"]},
        gate={"auto_admit": ">=1", "hold_majors": False},
        narrow=Narrow(caps={STEP: parse_range("<2")}),
    )
    entry = LockEntry(version="2.0.0", commit="c", content_hash="h", repository="r")
    with pytest.raises(CatalogueError, match="excluded by the space's narrowing"):
        pool.lookup(channel.name, STEP, 2, None, entry)
