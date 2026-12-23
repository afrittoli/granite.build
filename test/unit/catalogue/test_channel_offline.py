#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Admitted steps resolve, and stay admitted, without the step repository."""

import json
import shutil
from pathlib import Path

import pytest
from libgbtest.catalogue import git
from unit.catalogue.test_channel_pool import STEP, _pool, _step_repo

from gbcommon.catalogue.lockfile import LockEntry
from gbcommon.catalogue.signing import public_key_fingerprint
from gbcommon.catalogue.steprelease import tag_for
from gbserver.catalogue.channel_cache import ADMITTED, HELD
from gbserver.catalogue.errors import CatalogueError

pytestmark = pytest.mark.standalone

VERSIONS = ("1.0.0", "1.1.0")


@pytest.fixture
def setup(tmp_path: Path):
    """A refreshed channel offering two admitted versions of one step."""
    step = _step_repo(tmp_path, versions=VERSIONS)
    pool, channel, accepted, cache = _pool(
        tmp_path, step, {"versions": list(VERSIONS)}, gate={"auto_admit": ">=1"}
    )
    return step, pool, channel, accepted, cache


def _away(step, tmp_path: Path) -> Path:
    """Make the step repository unreachable; returns where it went."""
    away = tmp_path / "away"
    shutil.move(step.work, away)
    return away


def _files(cache, channel):
    return sorted((cache.root / "channels" / channel.name / "releases").iterdir())


def _identity(hit):
    return hit.version, hit.commit, hit.content_hash, hit.path


def _commit(step, message: str) -> None:
    git(step.work, "add", "-A")
    git(step.work, "commit", "-q", "-m", message)


def _entry(hit) -> LockEntry:
    return LockEntry(
        version=hit.version,
        commit=hit.commit,
        content_hash=hit.content_hash,
        repository=hit.repository,
    )


def _replace(step, version: str) -> None:
    """Release ``version`` a second time, with other content, properly signed."""
    git(step.work, "tag", "-d", tag_for(step.step, version))
    (step.work / step.step / "bash-v1" / "marker.txt").write_text("replaced")
    step.release(version)


def test_admitted_versions_resolve_without_the_step_repository(
    setup, tmp_path: Path
) -> None:
    step, pool, channel, _accepted, _cache = setup
    online = pool.lookup(channel.name, STEP, 1)
    lock = _entry(online)
    _away(step, tmp_path)

    assert _identity(pool.lookup(channel.name, STEP, 1)) == _identity(online)
    assert _identity(pool.lookup(channel.name, STEP, None)) == _identity(online)
    locked = pool.lookup(channel.name, STEP, 1, locked=lock)
    assert locked.locked and _identity(locked) == _identity(online)
    assert online.location == locked.location != ""


@pytest.mark.parametrize("content", [None, b"{", b"[]", b'{"record": 1}', b"\xff"])
def test_an_unusable_stored_release_is_fetched_again(
    setup, tmp_path: Path, content
) -> None:
    step, pool, channel, accepted, cache = setup
    online = pool.lookup(channel.name, STEP, 1)
    for path in _files(cache, channel):
        path.unlink() if content is None else path.write_bytes(content)

    assert _identity(pool.lookup(channel.name, STEP, 1)) == _identity(online)

    # The next refresh stores the releases again.
    cache.refresh(accepted, [accepted])
    _away(step, tmp_path)
    assert _identity(pool.lookup(channel.name, STEP, 1)) == _identity(online)


def test_an_edited_stored_release_is_not_used(setup, tmp_path: Path) -> None:
    step, pool, channel, accepted, cache = setup
    online = pool.lookup(channel.name, STEP, 1)
    for path in _files(cache, channel):
        data = json.loads(path.read_text())
        record = json.loads(data["record"])
        record["commit"] = "0" * 40
        data["record"] = json.dumps(record, sort_keys=True, separators=(",", ":"))
        path.write_text(json.dumps(data))

    assert _identity(pool.lookup(channel.name, STEP, 1)) == _identity(online)
    _away(step, tmp_path)
    with pytest.raises(CatalogueError, match="cannot fetch a verifiable release"):
        pool.lookup(channel.name, STEP, 1)
    # Nor does it keep the version admitted.
    result = cache.refresh(accepted, [accepted])
    assert result.versions == {STEP: {"1.0.0": HELD, "1.1.0": HELD}}


def test_the_stored_release_of_another_version_is_not_used(
    setup, tmp_path: Path
) -> None:
    step, pool, channel, _accepted, cache = setup
    old = cache._release_path(channel.name, STEP, "1.0.0")
    new = cache._release_path(channel.name, STEP, "1.1.0")
    shutil.copyfile(old, new)
    _away(step, tmp_path)
    with pytest.raises(CatalogueError, match="cannot fetch a verifiable release"):
        pool.lookup(channel.name, STEP, 1)


def test_an_edited_tree_is_not_served(setup, tmp_path: Path) -> None:
    step, pool, channel, _accepted, _cache = setup
    hit = pool.lookup(channel.name, STEP, 1)
    (hit.path / "bash-v1" / "marker.txt").write_text("edited")
    _away(step, tmp_path)
    with pytest.raises(CatalogueError, match="cannot fetch a verifiable release"):
        pool.lookup(channel.name, STEP, 1)


def test_an_outage_during_a_refresh_keeps_versions_admitted(
    setup, tmp_path: Path, caplog
) -> None:
    step, pool, channel, accepted, cache = setup
    away = _away(step, tmp_path)
    with caplog.at_level("WARNING"):
        result = cache.refresh(accepted, [accepted])
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}}
    assert result.held == {}
    assert "stays admitted on its stored release" in caplog.text
    assert pool.lookup(channel.name, STEP, 1).version == "1.1.0"

    shutil.move(away, step.work)
    result = cache.refresh(accepted, [accepted])
    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}}


@pytest.mark.parametrize("damage", ["signature", "removed"])
def test_a_refused_copy_holds_the_version_despite_the_stored_release(
    setup, damage
) -> None:
    step, pool, channel, accepted, cache = setup
    if damage == "signature":
        (step.work / STEP / "1.1.0.sig").write_text("bm90IGEgc2lnbmF0dXJl")
    else:
        (step.work / STEP / "1.1.0.json").unlink()
    _commit(step, "damage the record")

    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": HELD}}
    assert pool.lookup(channel.name, STEP, 1).version == "1.0.0"


def test_an_outage_does_not_keep_a_version_under_a_new_signer(
    setup, tmp_path: Path
) -> None:
    step, _pool_, channel, accepted, cache = setup
    # The index now names another signer for the repository, and carries
    # its key; the stored releases are signed with the old one.
    entry = step.repository_entry(steps={STEP: {"versions": list(VERSIONS)}})
    other = channel.public_key
    entry["signer"] = public_key_fingerprint(other.read_bytes())
    channel.publish(channel.index([entry]), keys={entry["signer"]: other})
    _away(step, tmp_path)

    result = cache.refresh(accepted, [accepted])

    assert ADMITTED not in result.versions.get(STEP, {}).values()


def test_a_replaced_release_is_held_until_approved(setup) -> None:
    step, pool, channel, accepted, cache = setup
    before = pool.lookup(channel.name, STEP, 1)
    stored = cache.stored_release(channel.name, STEP, "1.1.0")
    _replace(step, "1.1.0")

    result = cache.refresh(accepted, [accepted])

    assert result.versions == {STEP: {"1.0.0": ADMITTED, "1.1.0": HELD}}
    reason = result.held[STEP]["1.1.0"]
    assert before.commit in reason and before.content_hash in reason
    assert "it is now commit" in reason
    assert cache.stored_release(channel.name, STEP, "1.1.0") == stored

    assert cache.approve(accepted, STEP, "1.1.0") == ADMITTED
    after = pool.lookup(channel.name, STEP, 1)
    assert after.version == "1.1.0"
    assert after.commit != before.commit
    assert after.content_hash != before.content_hash


def test_a_withdrawn_version_is_not_served_from_its_stored_release(
    setup, tmp_path: Path
) -> None:
    step, pool, channel, _accepted, cache = setup
    lock = _entry(pool.lookup(channel.name, STEP, 1))
    _away(step, tmp_path)
    cache.withdraw(channel.name, STEP, "1.1.0", "wrong default")
    assert pool.lookup(channel.name, STEP, 1).version == "1.0.0"
    with pytest.raises(CatalogueError, match="is withdrawn: wrong default"):
        pool.lookup(channel.name, STEP, 1, locked=lock)
