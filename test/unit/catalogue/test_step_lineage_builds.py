#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The read-only step lineage APIs: finding builds, reading withdrawals.

``GET /channels/step-lineage/builds`` answers, after a withdrawal, which
builds ran what is now withdrawn: it matches the channel lineage records
step runs stored (``StoredStepRun.metadata["catalogue"]``, a JSON string;
see ``ChannelHit.lineage``) against the caller's filters, scoped by the
caller's space access like the build listing APIs.
``GET /channels/{name}/withdrawn`` reports a channel's currently withdrawn
versions from the server's cache.  The endpoints are called directly with a
fake request (the pattern of the API tests), the storages faked at the
seam the endpoint uses, and the channel cache rooted at a temporary store
through the settings override.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from libgbtest.catalogue import release_channel, release_step

from gbcommon.catalogue.signing import public_key_fingerprint
from gbserver.api import channels as channels_api
from gbserver.api.utils import NO_ACCESSIBLE_SPACE
from gbserver.catalogue.channel_cache import ChannelCache
from gbserver.catalogue.channels_config import parse_accepted_channels
from gbserver.catalogue.settings import override_catalogue_settings
from gbserver.storage.stored_build import StoredBuild
from gbserver.storage.stored_step_run import StoredStepRun
from gbserver.types.deployment import GBServerDeploymentSettings
from gbserver.types.status import Status

pytestmark = pytest.mark.standalone

STEP = "eval/score"

_HASH_A = "sha256:" + "a" * 64
_HASH_B = "sha256:" + "b" * 64


def _fake_request(login: str = "alice") -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            data={"user": SimpleNamespace(login=login, email=f"{login}@example.com")}
        )
    )


def _channel_record(
    channel="acme", step=STEP, version="1.0.0", content_hash=_HASH_A
) -> dict:
    """A channel step's stored lineage record (``ChannelHit.lineage``)."""
    return {
        "resolution": "channel",
        "channel": channel,
        "step": step,
        "major": 1,
        "version": version,
        "commit": "c" * 40,
        "content_hash": content_hash,
        "repository": "https://git.example.com/acme/eval-steps.git",
        "dir": step,
        "verified": True,
        "locked": False,
    }


def _step_run(build_id: str, metadata: dict) -> StoredStepRun:
    return StoredStepRun(
        build_id=build_id,
        target_id="target",
        definition_uri="space://steps/x",
        metadata=metadata,
    )


def _build(build_id: str, name: str, space_name: str) -> StoredBuild:
    return StoredBuild(
        uuid=build_id,
        name=name,
        space_name=space_name,
        source_uri="https://example.com/pr/1",
        username="alice",
        status=Status.SUCCESS,
    )


def _storage(step_runs, builds) -> SimpleNamespace:
    """A fake admin storage serving the step runs and builds as stored."""
    scanned = []

    def step_paged(**kwargs):
        scanned.append(True)
        yield step_runs

    def build_where(where=None, **kwargs):
        where = where or {}
        uuids = where.get("uuid")
        return [b for b in builds if uuids is None or b.uuid in uuids]

    storage = SimpleNamespace(
        step_storage=SimpleNamespace(get_paged=step_paged),
        build_storage=SimpleNamespace(get_by_where=build_where),
    )
    storage.scanned = scanned
    return storage


def _find(request, storage, **filters):
    """Call the endpoint with the storages and scoping patched at its seams."""
    with (
        patch.object(channels_api, "get_admin_storage", return_value=storage),
        patch.object(
            channels_api, "scope_space_name_filter", return_value=""
        ) as scope,
    ):
        result = channels_api.find_builds_by_step_lineage(request, **filters)
    scope.assert_called_once_with(request, "")
    return result


# ── GET /channels/step-lineage/builds ─────────────────────────────────────────


def test_find_builds_matches_by_content_hash() -> None:
    # The build that verified the hashed step tree matches, with or without
    # the sha256: prefix; the other build does not.
    runs = [
        _step_run("build-1", {"catalogue": json.dumps(_channel_record())}),
        _step_run(
            "build-2",
            {"catalogue": json.dumps(_channel_record(content_hash=_HASH_B))},
        ),
    ]
    storage = _storage(
        runs, [_build("build-1", "one", "demo"), _build("build-2", "two", "demo")]
    )

    result = _find(_fake_request(), storage, content_hash=_HASH_A)
    assert [entry.build_id for entry in result.builds] == ["build-1"]
    entry = result.builds[0]
    assert entry.name == "one"
    assert entry.space_name == "demo"
    assert entry.status == "SUCCESS"
    assert entry.channel == "acme"
    assert entry.step == STEP
    assert entry.version == "1.0.0"
    assert entry.content_hash == _HASH_A

    bare = _find(_fake_request(), storage, content_hash=_HASH_A[len("sha256:") :])
    assert [entry.build_id for entry in bare.builds] == ["build-1"]


def test_find_builds_matches_by_channel_step_and_version() -> None:
    # Naming the release outright is how `gb channel withdraw` finds the
    # builds that used the withdrawn version.
    runs = [
        _step_run("build-1", {"catalogue": json.dumps(_channel_record())}),
        _step_run(
            "build-2",
            {"catalogue": json.dumps(_channel_record(version="1.1.0"))},
        ),
    ]
    storage = _storage(
        runs, [_build("build-1", "one", "demo"), _build("build-2", "two", "demo")]
    )

    result = _find(_fake_request(), storage, channel="acme", step=STEP, version="1.0.0")
    assert [entry.build_id for entry in result.builds] == ["build-1"]
    assert result.builds[0].version == "1.0.0"

    # The filters narrow together: nothing ran 2.0.0.
    empty = _find(
        _fake_request(), storage, channel="acme", step=STEP, version="2.0.0"
    )
    assert empty.builds == []


def test_find_builds_requires_a_filter() -> None:
    storage = _storage([], [])
    with pytest.raises(HTTPException) as exc:
        _find(_fake_request(), storage)
    assert exc.value.status_code == 422


def test_find_builds_scopes_to_the_callers_spaces() -> None:
    runs = [
        _step_run("build-1", {"catalogue": json.dumps(_channel_record())}),
        _step_run("build-2", {"catalogue": json.dumps(_channel_record())}),
    ]
    storage = _storage(
        runs, [_build("build-1", "one", "space-A"), _build("build-2", "two", "space-B")]
    )
    request = _fake_request()
    with (
        patch.object(channels_api, "get_admin_storage", return_value=storage),
        patch.object(channels_api, "scope_space_name_filter", return_value=["space-A"]),
    ):
        result = channels_api.find_builds_by_step_lineage(
            request, content_hash=_HASH_A
        )
    # The space-B build matched the lineage but not the caller's access.
    assert [entry.build_id for entry in result.builds] == ["build-1"]

    # A requested space outside the caller's access never touches storage.
    untouched = _storage(runs, [])
    with (
        patch.object(channels_api, "get_admin_storage", return_value=untouched),
        patch.object(
            channels_api, "scope_space_name_filter", return_value=NO_ACCESSIBLE_SPACE
        ),
    ):
        result = channels_api.find_builds_by_step_lineage(
            request, content_hash=_HASH_A
        )
    assert result.builds == []
    assert untouched.scanned == []


def test_find_builds_skips_steps_without_a_channel_record() -> None:
    # A resolution record, an unparseable catalogue value and empty metadata
    # are not channel lineage records: they match nothing, without failing.
    runs = [
        _step_run("build-1", {"resolution": json.dumps({"resolution": "space"})}),
        _step_run("build-2", {"catalogue": "{not json"}),
        _step_run("build-3", {}),
        _step_run("build-4", {"catalogue": json.dumps([1, 2])}),
    ]
    storage = _storage(runs, [])

    result = _find(
        _fake_request(), storage, channel="acme", step=STEP, version="1.0.0"
    )
    assert result.builds == []


def test_find_builds_reports_each_build_once() -> None:
    # Two steps of one build both matched: the build appears once, with the
    # first record found for it.
    runs = [
        _step_run("build-1", {"catalogue": json.dumps(_channel_record())}),
        _step_run(
            "build-1",
            {"catalogue": json.dumps(_channel_record(version="1.1.0"))},
        ),
    ]
    storage = _storage(runs, [_build("build-1", "one", "demo")])

    result = _find(_fake_request(), storage, channel="acme")
    assert [entry.build_id for entry in result.builds] == ["build-1"]
    assert result.builds[0].version == "1.0.0"


def test_find_builds_without_matches_never_reads_builds() -> None:
    storage = _storage([], [])
    result = _find(_fake_request(), storage, content_hash=_HASH_A)
    assert result.builds == []
    # The step runs were scanned but no build was looked up: without a
    # match there is nothing to fetch or scope.
    storage.build_storage.get_by_where = lambda **kwargs: pytest.fail(
        "no build should be read without a match"
    )
    result = _find(_fake_request(), storage, content_hash=_HASH_B)
    assert result.builds == []


# ── GET /channels/{name}/withdrawn ────────────────────────────────────────────


def _settings(tmp_path: Path, channel) -> GBServerDeploymentSettings:
    return GBServerDeploymentSettings(
        catalogue_store_dir=str(tmp_path / "store"),
        accepted_channels=[
            {
                "name": channel.name,
                "uri": channel.uri,
                "keys": [channel.fingerprint],
                "gate": {"auto_admit": ">=1"},
            }
        ],
    )


def _publish(channel, step, spec) -> None:
    """Publish an index distributing ``step`` with the step spec (``spec``)."""
    channel.publish(
        channel.index([step.repository_entry(steps={STEP: spec})]),
        keys={public_key_fingerprint(step.public_key.read_bytes()): step.public_key},
    )


def _refreshed(tmp_path: Path, channel):
    """The channel's cache after a refresh, and its settings."""
    settings = _settings(tmp_path, channel)
    entry = {
        "name": channel.name,
        "uri": channel.uri,
        "keys": [channel.fingerprint],
        "gate": {"auto_admit": ">=1"},
    }
    accepted = parse_accepted_channels([entry])[0]
    cache = ChannelCache(Path(settings.catalogue_store_dir))
    cache.refresh(accepted, [accepted])
    return cache, settings


def test_channel_withdrawn_reports_cache_and_index_withdrawals(
    tmp_path: Path,
) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0", "1.1.0"))
    channel = release_channel(tmp_path)
    # The index itself lists 1.0.0 withdrawn; 1.1.0 is admitted.
    _publish(channel, step, {"versions": ["1.0.0", "1.1.0"], "withdrawn": ["1.0.0"]})
    cache, settings = _refreshed(tmp_path, channel)
    # An admin withdraws 1.1.0 with a reason.
    cache.withdraw(channel.name, STEP, "1.1.0", "broken upstream")

    with override_catalogue_settings(settings):
        result = channels_api.channel_withdrawn(channel.name, _fake_request())

    assert result.channel == channel.name
    assert result.withdrawn == {STEP: {"1.0.0": "", "1.1.0": "broken upstream"}}


def test_channel_withdrawn_refuses_an_unknown_channel(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    with override_catalogue_settings(_settings(tmp_path, channel)):
        with pytest.raises(HTTPException, match="No accepted channel"):
            channels_api.channel_withdrawn("nosuch", _fake_request())


def test_channel_withdrawn_of_a_channel_withdrawn_nothing(tmp_path: Path) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    _cache, settings = _refreshed(tmp_path, channel)

    with override_catalogue_settings(settings):
        result = channels_api.channel_withdrawn(channel.name, _fake_request())

    assert result.withdrawn == {}
