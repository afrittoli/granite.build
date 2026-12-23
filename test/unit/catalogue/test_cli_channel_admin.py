#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The ``gb channel`` admin commands and the server endpoints behind them.

The commands are driven with :class:`click.testing.CliRunner` against the
REST client helpers patched at ``gbcli.utils.gbserver`` (the same seam the
other CLI command tests use), and the endpoints are called directly with a
fake request (the pattern of the API tests), with the channel cache rooted
at a temporary store through the settings override.
"""

import io
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import click
import pytest
import requests
import yaml
from click.testing import CliRunner
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from libgbtest.catalogue import (
    git,
    new_keypair,
    release_channel,
    release_step,
)

from gbcli.commands.command_channel import cli as channel_cli
from gbcli.commands.command_space import cli as space_cli
from gbcli.utils import gbcredentials as gbcredentials_module
from gbcli.utils import gbserver as gbserver_client
from gbcli.utils.gbserver_errors import GBServerHTTPError
from gbcommon.catalogue.channel import load_channel_index, sign_channel_index
from gbcommon.catalogue.signing import public_key_fingerprint, sign_blob
from gbcommon.uri.git import GitURI
from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.api import channels as channels_api
from gbserver.catalogue.channel_cache import (
    ADMITTED,
    HELD,
    PENDING,
    ChannelCache,
)
from gbserver.catalogue.channels_config import SpaceChannel, parse_accepted_channels
from gbserver.catalogue.settings import override_catalogue_settings
from gbserver.cli import _validate_accepted_channels
from gbserver.spaces.db_space import channel_state_key, create_space, make_db_uri
from gbserver.storage.stored_space import RepoSnapshot, StoredSpace
from gbserver.types.deployment import GBServerDeploymentSettings

pytestmark = pytest.mark.standalone

STEP = "eval/score"


def _invoke(group, args):
    return CliRunner(mix_stderr=False).invoke(group, [str(a) for a in args])


def _fake_request(login: str = "admin") -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            data={"user": SimpleNamespace(login=login, email=f"{login}@example.com")}
        )
    )


def _publish(channel, step, spec, **kwargs):
    """Publish an index distributing ``step`` with the step spec (``spec``)."""
    return channel.publish(
        channel.index([step.repository_entry(steps={STEP: spec})]),
        keys={public_key_fingerprint(step.public_key.read_bytes()): step.public_key},
        **kwargs,
    )


def _settings(tmp_path: Path, channel, gate=None) -> GBServerDeploymentSettings:
    entry = {
        "name": channel.name,
        "uri": channel.uri,
        "keys": [channel.fingerprint],
    }
    if gate is not None:
        entry["gate"] = gate
    return GBServerDeploymentSettings(
        catalogue_store_dir=str(tmp_path / "store"),
        accepted_channels=[entry],
    )


def _step_repo(tmp_path: Path, versions=("1.0.0",)):
    """A step repo whose releases carry a bash implementation."""
    released = release_step(tmp_path, step=STEP, versions=())
    for version in versions:
        major = int(version.split(".")[0])
        impl = released.work / STEP / f"bash-v{major}"
        impl.mkdir(parents=True, exist_ok=True)
        (impl / "step.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": STEP.rsplit("/", 1)[-1],
                    "version": "v1",
                    "type": "custom",
                    "implements": f"{STEP}@{major}",
                    "environment_configs": {"Bash": {}},
                }
            )
        )
        (impl / "marker.txt").write_text(f"{STEP}:{version}")
        released.release(version)
    return released


def _space_dir(tmp_path: Path, name: str, channels) -> Path:
    """A local space directory whose space.yaml names ``name``."""
    space_dir = tmp_path / "space"
    space_dir.mkdir(exist_ok=True)
    (space_dir / "space.yaml").write_text(
        yaml.safe_dump(
            {
                "name": name,
                "secret_manager": {"type": "local", "config": {}},
                "channels": channels,
            }
        )
    )
    return space_dir


def _db_space(name: str, space_yaml: str) -> StoredSpace:
    """A db-backed stored space whose snapshot holds ``space_yaml``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("space.yaml", space_yaml)
    snapshot = RepoSnapshot(
        source_uri="https://github.example.com/org/space",
        source_ref="gbspace-config",
    )
    snapshot.save_archive(buf.getvalue())
    return StoredSpace(
        name=name,
        git_repo_uri="https://github.example.com/org/space",
        space_uri=make_db_uri(name),
        space=snapshot,
    )


def _storage_with(space) -> SimpleNamespace:
    return SimpleNamespace(
        space_storage=SimpleNamespace(get_by_name=lambda name: space)
    )


@pytest.fixture(name="published")
def _published(tmp_path: Path):
    """A channel with one step version distributed, and its settings."""
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    commit = _publish(channel, step, {"versions": ["1.0.0"]})
    settings = _settings(tmp_path, channel, gate={"auto_admit": ">=1"})
    return step, channel, commit, settings


@pytest.fixture(name="as_admin")
def _as_admin():
    """Patch the endpoint module's access checks and storage to admit an admin."""
    storage = SimpleNamespace(
        space_storage=SimpleNamespace(
            get_by_name=lambda name: SimpleNamespace(name=name, git_repo_uri="")
        )
    )
    patchers = [
        patch.object(channels_api, "is_super_admin", return_value=True),
        patch.object(channels_api, "is_space_admin", return_value=True),
        patch.object(channels_api, "get_admin_storage", return_value=storage),
    ]
    for patcher in patchers:
        patcher.start()
    yield
    for patcher in patchers:
        patcher.stop()


@pytest.fixture(name="as_space_admin")
def _as_space_admin():
    """Patch the endpoint module's access checks to admit a space admin only."""
    storage = SimpleNamespace(
        space_storage=SimpleNamespace(
            get_by_name=lambda name: SimpleNamespace(name=name, git_repo_uri="")
        )
    )
    patchers = [
        patch.object(channels_api, "is_super_admin", return_value=False),
        patch.object(channels_api, "is_space_admin", return_value=True),
        patch.object(channels_api, "get_admin_storage", return_value=storage),
    ]
    for patcher in patchers:
        patcher.start()
    yield
    for patcher in patchers:
        patcher.stop()


@pytest.fixture(name="token")
def _token():
    with patch.object(gbcredentials_module, "get_user_token", return_value="token"):
        yield "token"


# ── CLI commands (the REST client helpers patched) ───────────────────────────


def test_channel_refresh_prints_the_summary(published, token) -> None:
    _step, _channel, commit, _settings = published
    with patch.object(
        gbserver_client,
        "channel_refresh",
        return_value={
            "channel": "acme",
            "index_commit": commit,
            "previous_commit": "",
            "versions": {STEP: {"1.0.0": "admitted", "1.1.0": "pending"}},
        },
    ) as refresh:
        result = _invoke(channel_cli, ["refresh", "acme"])
    assert result.exit_code == 0, result.stderr
    assert f"refreshed acme at {commit}" in result.stdout
    assert "1 admitted, 1 pending, 0 rejected, 0 withdrawn" in result.stdout
    refresh.assert_called_once_with(token, "acme")


def test_channel_approve_and_withdraw(published, token) -> None:
    with patch.object(gbserver_client, "channel_approve", return_value={}) as approve:
        result = _invoke(channel_cli, ["approve", "acme", STEP, "1.0.0"])
    assert result.exit_code == 0, result.stderr
    assert f"approved acme {STEP} 1.0.0" in result.stdout
    approve.assert_called_once_with(token, "acme", STEP, "1.0.0")

    with (
        patch.object(gbserver_client, "channel_withdraw", return_value={}) as withdraw,
        patch.object(
            gbserver_client,
            "channel_step_lineage_builds",
            return_value={"builds": []},
        ),
    ):
        result = _invoke(
            channel_cli,
            ["withdraw", "acme", STEP, "1.0.0", "--reason", "broken upstream"],
        )
    assert result.exit_code == 0, result.stderr
    assert f"withdrawn acme {STEP} 1.0.0 (broken upstream)" in result.stdout
    withdraw.assert_called_once_with(token, "acme", STEP, "1.0.0", "broken upstream")


def test_channel_withdraw_prints_the_builds_that_used_the_version(
    published, token
) -> None:
    builds = {
        "builds": [
            {
                "build_id": "b" * 36,
                "name": "nightly-eval",
                "space_name": "demo",
                "status": "SUCCESS",
                "created_time": "2026-01-02T00:00:00Z",
                "channel": "acme",
                "step": STEP,
                "version": "1.0.0",
                "content_hash": "sha256:" + "a" * 64,
            }
        ]
    }
    with (
        patch.object(gbserver_client, "channel_withdraw", return_value={}),
        patch.object(
            gbserver_client, "channel_step_lineage_builds", return_value=builds
        ) as lineage,
    ):
        result = _invoke(
            channel_cli,
            ["withdraw", "acme", STEP, "1.0.0", "--reason", "broken upstream"],
        )
    assert result.exit_code == 0, result.stderr
    assert f"builds that used acme {STEP} 1.0.0:" in result.stdout
    assert f"{'b' * 36} nightly-eval demo SUCCESS" in result.stdout
    # The listing queries by the withdrawn release, read-only.
    lineage.assert_called_once_with(token, channel="acme", step=STEP, version="1.0.0")


def test_channel_withdraw_prints_no_builds_when_none_used_the_version(
    published, token
) -> None:
    with (
        patch.object(gbserver_client, "channel_withdraw", return_value={}),
        patch.object(
            gbserver_client,
            "channel_step_lineage_builds",
            return_value={"builds": []},
        ),
    ):
        result = _invoke(
            channel_cli,
            ["withdraw", "acme", STEP, "1.0.0", "--reason", "broken upstream"],
        )
    assert result.exit_code == 0, result.stderr
    assert f"no build on this server used acme {STEP} 1.0.0" in result.stdout


def test_channel_withdraw_warns_when_the_build_listing_fails(published, token) -> None:
    # The withdrawal itself succeeded, so a listing that fails is a warning,
    # never a failed command.
    error = GBServerHTTPError(503, "The lineage index could not be read")
    with (
        patch.object(gbserver_client, "channel_withdraw", return_value={}),
        patch.object(gbserver_client, "channel_step_lineage_builds", side_effect=error),
    ):
        result = _invoke(
            channel_cli,
            ["withdraw", "acme", STEP, "1.0.0", "--reason", "broken upstream"],
        )
    assert result.exit_code == 0, result.stderr
    assert f"withdrawn acme {STEP} 1.0.0 (broken upstream)" in result.stdout
    assert "cannot list the builds that used" in result.stderr


def test_channel_commands_refuse_a_malformed_version(published) -> None:
    result = _invoke(channel_cli, ["approve", "acme", STEP, "1.0"])
    assert result.exit_code == 1
    assert "VERSION must be MAJOR.MINOR.PATCH" in result.stderr
    result = _invoke(channel_cli, ["withdraw", "acme", STEP, "1.0", "--reason", "x"])
    assert result.exit_code == 1
    assert "VERSION must be MAJOR.MINOR.PATCH" in result.stderr


def test_channel_commands_refuse_a_version_with_leading_zeros(published) -> None:
    # "01.2.3" would be a different admission key from "1.2.3": refusing
    # the non-canonical spelling keeps a withdrawal from silently missing
    # the version it meant to pull.
    result = _invoke(channel_cli, ["withdraw", "acme", STEP, "01.2.3", "--reason", "x"])
    assert result.exit_code == 1
    assert "VERSION must be MAJOR.MINOR.PATCH" in result.stderr
    result = _invoke(channel_cli, ["approve", "acme", STEP, "00.1.0"])
    assert result.exit_code == 1
    assert "VERSION must be MAJOR.MINOR.PATCH" in result.stderr


def test_channel_status_prints_versions_and_states(published, token) -> None:
    with patch.object(
        gbserver_client,
        "channel_status",
        return_value={
            "channel": "acme",
            "index_commit": "c" * 40,
            "versions": {STEP: {"1.0.0": "admitted", "1.1.0": "pending"}},
        },
    ) as status:
        result = _invoke(channel_cli, ["status", "acme"])
    assert result.exit_code == 0, result.stderr
    assert "channel acme at " + "c" * 40 in result.stdout
    assert f"{STEP}:" in result.stdout
    assert "1.0.0 admitted" in result.stdout
    assert "1.1.0 pending" in result.stdout
    status.assert_called_once_with(token, "acme")


def test_channel_refresh_reports_held_versions(published, token) -> None:
    _step, _channel, commit, _settings = published
    with patch.object(
        gbserver_client,
        "channel_refresh",
        return_value={
            "channel": "acme",
            "index_commit": commit,
            "previous_commit": "",
            "versions": {STEP: {"1.0.0": "admitted", "1.1.0": "held"}},
            "held": {STEP: {"1.1.0": "the release record does not verify: bad"}},
        },
    ):
        result = _invoke(channel_cli, ["refresh", "acme"])
    assert result.exit_code == 0, result.stderr
    assert "1 admitted, 0 pending, 0 rejected, 0 withdrawn, 1 held" in result.stdout
    assert (
        f"held {STEP} 1.1.0: the release record does not verify: bad" in result.stdout
    )


def test_channel_status_shows_held_versions_and_an_unpinned_signer(
    published, token
) -> None:
    with patch.object(
        gbserver_client,
        "channel_status",
        return_value={
            "channel": "acme",
            "index_commit": "c" * 40,
            "versions": {STEP: {"1.0.0": "admitted", "1.1.0": "held"}},
            "held": {STEP: {"1.1.0": "the release record does not verify: bad"}},
            "signer_pinned": False,
        },
    ):
        result = _invoke(channel_cli, ["status", "acme"])
    assert result.exit_code == 0, result.stderr
    assert "signer not pinned" in result.stdout
    assert "1.1.0 held (the release record does not verify: bad)" in result.stdout
    # A pinned signer is not called out.
    with patch.object(
        gbserver_client,
        "channel_status",
        return_value={
            "channel": "acme",
            "index_commit": "c" * 40,
            "versions": {STEP: {"1.0.0": "admitted"}},
            "held": {},
            "signer_pinned": True,
        },
    ):
        result = _invoke(channel_cli, ["status", "acme"])
    assert result.exit_code == 0, result.stderr
    assert "signer not pinned" not in result.stdout


def test_channel_admin_commands_report_server_errors(published, token) -> None:
    error = GBServerHTTPError(400, "no accepted key verified the index")
    with patch.object(gbserver_client, "channel_refresh", side_effect=error):
        result = _invoke(channel_cli, ["refresh", "acme"])
    assert result.exit_code == 1
    assert "cannot refresh channel 'acme'" in result.stderr
    assert "no accepted key verified the index" in result.stderr


def test_space_channels_update_prints_each_channel(published, token) -> None:
    with patch.object(
        gbserver_client,
        "space_channels_update",
        return_value={
            "space": "demo",
            "channels": [{"name": "acme", "accepted_index_commit": "a" * 40}],
        },
    ) as update:
        result = _invoke(space_cli, ["channels", "update", "demo"])
    assert result.exit_code == 0, result.stderr
    assert f"updated demo channel acme at {'a' * 40}" in result.stdout
    update.assert_called_once_with(token, "demo", None)

    with patch.object(
        gbserver_client,
        "space_channels_update",
        return_value={"space": "demo", "channels": []},
    ):
        result = _invoke(space_cli, ["channels", "update", "demo", "acme"])
    assert result.exit_code == 0, result.stderr
    assert "no channel of demo was due for an update" in result.stdout


def test_space_channels_update_reports_server_errors(published, token) -> None:
    error = GBServerHTTPError(401, "Admin access required")
    with patch.object(gbserver_client, "space_channels_update", side_effect=error):
        result = _invoke(space_cli, ["channels", "update", "demo"])
    assert result.exit_code == 1
    assert "Admin access required" in result.stderr


def test_channel_commands_report_a_connection_failure(published, token) -> None:
    with (
        patch.object(
            gbserver_client,
            "channel_refresh",
            side_effect=requests.ConnectionError("refused"),
        ),
        patch(
            "gbcli.utils.context.server_url",
            return_value="https://gb.example.com",
        ),
    ):
        result = _invoke(channel_cli, ["refresh", "acme"])

    assert result.exit_code == 1
    assert "cannot connect to gbserver at https://gb.example.com" in result.stderr


def test_space_channels_update_reports_a_connection_failure(published, token) -> None:
    with (
        patch.object(
            gbserver_client,
            "space_channels_update",
            side_effect=requests.ConnectionError("refused"),
        ),
        patch(
            "gbcli.utils.context.server_url",
            return_value="https://gb.example.com",
        ),
    ):
        result = _invoke(space_cli, ["channels", "update", "demo"])

    assert result.exit_code == 1
    assert "cannot connect to gbserver at https://gb.example.com" in result.stderr


# ── the endpoints, called directly with a fake admin request ─────────────────


def test_refresh_endpoint_refreshes_the_cache(published, as_admin) -> None:
    _step, channel, commit, settings = published
    with override_catalogue_settings(settings):
        result = channels_api.refresh_channel(channel.name, _fake_request())
    assert result["channel"] == channel.name
    assert result["index_commit"] == commit
    assert result["versions"] == {STEP: {"1.0.0": ADMITTED}}


def test_refresh_endpoint_refuses_an_unknown_channel(published, as_admin) -> None:
    _step, _channel, _commit, settings = published
    with override_catalogue_settings(settings):
        with pytest.raises(HTTPException, match="No accepted channel"):
            channels_api.refresh_channel("nosuch", _fake_request())


def test_refresh_endpoint_needs_an_admin(published) -> None:
    _step, channel, _commit, settings = published
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "is_super_admin", return_value=False),
    ):
        with pytest.raises(HTTPException, match="Admin access required"):
            channels_api.refresh_channel(channel.name, _fake_request())


def test_approve_and_withdraw_endpoints(tmp_path: Path, as_admin) -> None:
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    settings = _settings(
        tmp_path, channel, gate={"auto_admit": ">=2", "manual_approval": True}
    )
    request = _fake_request()
    with override_catalogue_settings(settings):
        refreshed = channels_api.refresh_channel(channel.name, request)
        assert refreshed["versions"] == {STEP: {"1.0.0": PENDING}}
        approved = channels_api.approve_version(
            channel.name,
            channels_api.VersionRequest(step=STEP, version="1.0.0"),
            request,
        )
        assert approved == {
            "channel": channel.name,
            "step": STEP,
            "version": "1.0.0",
        }
        withdrawn = channels_api.withdraw_version(
            channel.name,
            channels_api.WithdrawRequest(
                step=STEP, version="1.0.0", reason="broken upstream"
            ),
            request,
        )
        assert withdrawn["reason"] == "broken upstream"
        status = channels_api.channel_status(channel.name, request)
    assert status["versions"] == {STEP: {"1.0.0": "withdrawn"}}


def test_refresh_holds_a_version_and_approve_reverifies(
    tmp_path: Path, as_admin
) -> None:
    """A version whose record stops verifying is held; approval re-verifies.

    The refresh endpoint re-verifies every admitted version's release
    record, holds one that no longer verifies and reports it (with its
    reason); the approve endpoint refuses a held version while its record
    still fails and admits it once the record verifies again.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    settings = _settings(tmp_path, channel, gate={"auto_admit": ">=1"})
    request = _fake_request()
    record = (step.work / STEP / "1.0.0.json").read_bytes()
    with override_catalogue_settings(settings):
        refreshed = channels_api.refresh_channel(channel.name, request)
        assert refreshed["versions"] == {STEP: {"1.0.0": ADMITTED}}
        assert refreshed["held"] == {}

        # The record's signature breaks: the next refresh holds the version.
        (step.work / STEP / "1.0.0.sig").write_text("not a signature", encoding="utf-8")
        git(step.work, "add", "-A")
        git(step.work, "commit", "-q", "-m", "break the record")
        refreshed = channels_api.refresh_channel(channel.name, request)
        assert refreshed["versions"] == {STEP: {"1.0.0": HELD}}
        (reason,) = refreshed["held"][STEP].values()
        assert "does not verify" in reason
        status = channels_api.channel_status(channel.name, request)
        assert status["versions"] == {STEP: {"1.0.0": "held"}}
        assert status["held"] == refreshed["held"]
        assert status["signer_pinned"] is True

        # The approval re-verifies and refuses while the record still fails.
        with pytest.raises(HTTPException, match="held and still does not verify"):
            channels_api.approve_version(
                channel.name,
                channels_api.VersionRequest(step=STEP, version="1.0.0"),
                request,
            )

        # Signed again with the repository's signer: the approval brings
        # the version back.
        (step.work / STEP / "1.0.0.sig").write_text(
            sign_blob(record, step.private_key.read_bytes()), encoding="utf-8"
        )
        git(step.work, "add", "-A")
        git(step.work, "commit", "-q", "-m", "fix the record")
        approved = channels_api.approve_version(
            channel.name,
            channels_api.VersionRequest(step=STEP, version="1.0.0"),
            request,
        )
        assert approved["version"] == "1.0.0"
        status = channels_api.channel_status(channel.name, request)
    assert status["versions"] == {STEP: {"1.0.0": ADMITTED}}
    assert status["held"] == {}


def test_an_unpinned_channel_is_accepted_on_a_development_server(
    tmp_path: Path, as_admin
) -> None:
    """A channel without a pinned signer refreshes on a development server.

    The default (standalone) settings are a development server: the channel
    is accepted with no pinned keys, its index verifies against the keys
    its own repository carries, and its status reports the signer as not
    pinned.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["1.0.0"]})
    settings = GBServerDeploymentSettings(
        catalogue_store_dir=str(tmp_path / "store"),
        accepted_channels=[
            {
                "name": channel.name,
                "uri": channel.uri,
                "keys": [],
                "gate": {"auto_admit": ">=1"},
            }
        ],
    )
    request = _fake_request()
    with override_catalogue_settings(settings):
        refreshed = channels_api.refresh_channel(channel.name, request)
        assert refreshed["versions"] == {STEP: {"1.0.0": ADMITTED}}
        status = channels_api.channel_status(channel.name, request)
    assert status["signer_pinned"] is False

    # A production server refuses the same channel outright, at the
    # setting: no unpinned channel is ever accepted on one.
    production = GBServerDeploymentSettings(
        mode="shared",
        deployment_name="prod",
        catalogue_store_dir=str(tmp_path / "store"),
        accepted_channels=[{"name": channel.name, "uri": channel.uri, "keys": []}],
    )
    with override_catalogue_settings(production):
        with pytest.raises(ValueError, match="no signer public key"):
            channels_api.refresh_channel(channel.name, request)


def test_space_update_endpoint_moves_to_the_cached_index_without_refreshing(
    published, as_admin
) -> None:
    step, channel, commit, settings = published
    request = _fake_request()
    subscriptions = [SpaceChannel(name=channel.name)]
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "_space_subscriptions", return_value=subscriptions),
    ):
        # The channel was never refreshed: the update refuses to move the
        # space, and refreshes nothing itself.
        with pytest.raises(HTTPException, match="never refreshed"):
            channels_api.update_space_channels(
                "demo", channels_api.SpaceUpdateRequest(), request
            )

        # A super-admin refresh caches the index; the update moves the
        # space to the commit the refresh verified.
        channels_api.refresh_channel(channel.name, request)
        updated = channels_api.update_space_channels(
            "demo", channels_api.SpaceUpdateRequest(), request
        )
        assert updated.channels[0].name == channel.name
        assert updated.channels[0].accepted_index_commit == commit

        # A newer index the server never refreshed: the update keeps the
        # space on the cached commit, whatever the channel repo now says.
        step.release("1.1.0")
        _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]})
        updated = channels_api.update_space_channels(
            "demo", channels_api.SpaceUpdateRequest(), request
        )
        assert updated.channels[0].accepted_index_commit == commit

        # A tampered index fails the super-admin refresh, never the update;
        # the space keeps the commit it accepted before.
        mallory_private, _mallory_public = new_keypair(channel.work.parent, "mallory")
        wrong = sign_channel_index(
            load_channel_index(channel.work), mallory_private.read_bytes()
        )
        _publish(channel, step, {"versions": ["1.0.0", "1.1.0"]}, signature=wrong)
        with pytest.raises(HTTPException, match="no accepted key verified"):
            channels_api.refresh_channel(channel.name, request)
        updated = channels_api.update_space_channels(
            "demo", channels_api.SpaceUpdateRequest(), request
        )
        assert updated.channels[0].accepted_index_commit == commit
    cache = ChannelCache(Path(settings.catalogue_store_dir))
    assert cache.space_commit("demo", channel.name) == commit
    assert cache.index_commit(channel.name) == commit
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}


def test_space_update_endpoint_updates_a_named_channel(published, as_admin) -> None:
    _step, channel, commit, settings = published
    with (
        override_catalogue_settings(settings),
        patch.object(
            channels_api,
            "_space_subscriptions",
            return_value=[SpaceChannel(name=channel.name)],
        ),
    ):
        # The update records an already-refreshed index commit; it never
        # refreshes the channel itself.
        channels_api.refresh_channel(channel.name, _fake_request())
        updated = channels_api.update_space_channels(
            "demo",
            channels_api.SpaceUpdateRequest(name=channel.name),
            _fake_request(),
        )
    assert updated.channels[0].accepted_index_commit == commit
    cache = ChannelCache(Path(settings.catalogue_store_dir))
    assert cache.space_commit("demo", channel.name) == commit


def test_space_update_computes_every_due_channel_before_moving_any(
    published, as_admin
) -> None:
    _step, channel, _commit, settings = published
    subscriptions = [
        SpaceChannel(name=channel.name),
        SpaceChannel(name="other", schedule="banana"),
    ]
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "_space_subscriptions", return_value=subscriptions),
    ):
        channels_api.refresh_channel(channel.name, _fake_request())
        with pytest.raises(HTTPException, match="unsupported schedule 'banana'"):
            channels_api.update_space_channels(
                "demo", channels_api.SpaceUpdateRequest(), _fake_request()
            )

    # The valid channel was not moved before the bad schedule was found.
    cache = ChannelCache(Path(settings.catalogue_store_dir))
    assert cache.space_commit("demo", channel.name) == ""


def test_space_update_endpoint_refuses_a_channel_the_space_does_not_subscribe_to(
    published, as_admin
) -> None:
    _step, channel, _commit, settings = published
    request = _fake_request()
    # The channel is accepted by the server, but the space's space.yaml
    # subscribes to no channel of that name: the update is refused, so no
    # orphan subscription state is written for it.
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "_space_subscriptions", return_value=[]),
    ):
        with pytest.raises(HTTPException, match="subscribes to no channel"):
            channels_api.update_space_channels(
                "demo",
                channels_api.SpaceUpdateRequest(name=channel.name),
                request,
            )
    cache = ChannelCache(Path(settings.catalogue_store_dir))
    assert cache.space_commit("demo", channel.name) == ""


def test_space_update_endpoint_never_runs_the_gate_for_a_space_admin(
    tmp_path: Path, as_space_admin
) -> None:
    """A space admin's update records the cached commit; the gate never runs.

    The refresh (which admits versions deployment-wide) needs a super-admin;
    a space admin's update only moves the space's subscriptions to index
    commits a refresh already verified.
    """
    step = release_step(tmp_path, step=STEP, versions=("1.0.0",))
    channel = release_channel(tmp_path)
    commit = _publish(channel, step, {"range": ">=1"})
    settings = _settings(tmp_path, channel, gate={"auto_admit": ">=1"})
    accepted = parse_accepted_channels(
        [
            {
                "name": channel.name,
                "uri": channel.uri,
                "keys": [channel.fingerprint],
                "gate": {"auto_admit": ">=1"},
            }
        ]
    )[0]
    cache = ChannelCache(Path(settings.catalogue_store_dir))
    cache.refresh(accepted, [accepted])

    # The step repository offers a new in-range tag and the channel
    # republishes its index: a space admin's update must neither admit the
    # new version nor move the space to the unverified index.
    step.release("1.1.0")
    second = _publish(channel, step, {"range": ">=1"})
    with (
        override_catalogue_settings(settings),
        patch.object(
            channels_api,
            "_space_subscriptions",
            return_value=[SpaceChannel(name=channel.name)],
        ),
    ):
        updated = channels_api.update_space_channels(
            "demo", channels_api.SpaceUpdateRequest(), _fake_request()
        )
    assert updated.channels[0].accepted_index_commit == commit
    assert cache.space_commit("demo", channel.name) == commit
    assert cache.index_commit(channel.name) == commit
    assert cache.admission(channel.name) == {STEP: {"1.0.0": ADMITTED}}

    # A super-admin's refresh admits the new version and caches the new
    # index; only then does a space update move the space to it.
    cache.refresh(accepted, [accepted])
    assert cache.admission(channel.name) == {
        STEP: {"1.0.0": ADMITTED, "1.1.0": ADMITTED}
    }
    with (
        override_catalogue_settings(settings),
        patch.object(
            channels_api,
            "_space_subscriptions",
            return_value=[SpaceChannel(name=channel.name)],
        ),
    ):
        updated = channels_api.update_space_channels(
            "demo", channels_api.SpaceUpdateRequest(), _fake_request()
        )
    assert updated.channels[0].accepted_index_commit == second
    assert cache.space_commit("demo", channel.name) == second


def test_space_subscriptions_reads_a_db_space(tmp_path: Path) -> None:
    """A db:// space's space.yaml is read from its stored snapshot."""
    row = _db_space(
        "dbspace",
        yaml.safe_dump(
            {
                "name": "yaml-name",
                "secret_manager": {"type": "local", "config": {}},
                "channels": [{"name": "acme"}],
            }
        ),
    )
    settings = GBServerDeploymentSettings(
        accepted_channels=[
            {
                "name": "acme",
                "uri": "https://github.com/acme/channel.git",
                "keys": ["ab" * 32],
            }
        ]
    )
    with (
        override_catalogue_settings(settings),
        patch.object(
            channels_api, "get_admin_storage", return_value=_storage_with(row)
        ),
    ):
        subscriptions = channels_api._space_subscriptions("dbspace")

    assert [subscription.name for subscription in subscriptions] == ["acme"]


def test_space_subscriptions_reads_a_git_space_on_its_config_branch(
    tmp_path: Path, monkeypatch
) -> None:
    """A git space is read at its config branch, not the default branch."""
    repo = tmp_path / "space-repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "space.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "main-space",
                "secret_manager": {"type": "local", "config": {}},
                "channels": [],
            }
        )
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "main")
    git(repo, "checkout", "-q", "-b", "gbspace-config")
    (repo / "space.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "config-space",
                "secret_manager": {"type": "local", "config": {}},
                "channels": [{"name": "acme"}],
            }
        )
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "config")

    row = StoredSpace(
        name="gitspace",
        git_repo_uri="git+ssh://example.com/org/space.git",
        space_uri=("git+ssh://example.com/org/space.git@gbspace-config#subdirectory="),
    )
    settings = GBServerDeploymentSettings(
        accepted_channels=[
            {
                "name": "acme",
                "uri": "https://github.com/acme/channel.git",
                "keys": ["ab" * 32],
            }
        ]
    )
    # The URI keeps its @gbspace-config ref; only the clone URL is local.
    monkeypatch.setenv("GBSERVER_GIT_TRANSPORT", "ssh")
    monkeypatch.setattr(GitURI, "get_repo_url", lambda self: str(repo))
    with (
        override_catalogue_settings(settings),
        patch.object(
            channels_api, "get_admin_storage", return_value=_storage_with(row)
        ),
    ):
        subscriptions = channels_api._space_subscriptions("gitspace")

    assert [subscription.name for subscription in subscriptions] == ["acme"]


def test_update_and_build_agree_on_an_aliased_space(tmp_path: Path) -> None:
    """An update under one name serves a build under another name of the space."""
    step = _step_repo(tmp_path)
    channel = release_channel(tmp_path)
    commit = _publish(channel, step, {"versions": ["1.0.0"]})
    settings = _settings(tmp_path, channel, gate={"auto_admit": ">=1"})
    space_dir = _space_dir(tmp_path, "yaml-name", [{"name": channel.name}])
    row = StoredSpace(
        name="registered",
        git_repo_uri=space_dir.resolve().as_uri(),
        space_uri=space_dir.resolve().as_uri(),
    )
    request = _fake_request()
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "is_super_admin", return_value=True),
        patch.object(channels_api, "is_space_admin", return_value=True),
        patch.object(
            channels_api, "get_admin_storage", return_value=_storage_with(row)
        ),
    ):
        channels_api.refresh_channel(channel.name, request)
        updated = channels_api.update_space_channels(
            "registered", channels_api.SpaceUpdateRequest(), request
        )

    assert updated.channels[0].accepted_index_commit == commit
    cache = ChannelCache(Path(settings.catalogue_store_dir))
    alias = StoredSpace(name="alias", git_repo_uri=row.git_repo_uri)
    assert channel_state_key(alias) == channel_state_key(row)
    assert cache.space_commit(channel_state_key(row), channel.name) == commit
    assert cache.space_commit("yaml-name", channel.name) == ""

    # A build in the alias loads the same space, although space.yaml and the
    # registration say other names.
    with override_catalogue_settings(settings):
        create_space(alias)
        with SpaceURI.with_current_env_class_name("Bash"):
            resolved = URI.get_uri(f"space://steps/{channel.name}:{STEP}@1")
        path = Path(urlparse(resolved.uri.geturl()).path)
        assert (path / "marker.txt").read_text() == f"{STEP}:1.0.0"
    SpaceURI.set_channels(None)
    SpaceURI.set_baseuris(["file:"], {})


def test_spaces_of_one_repository_are_separate_on_a_shared_server(monkeypatch) -> None:
    """Access is checked by name, so one space's admin cannot move another's."""
    rows = [
        StoredSpace(name=name, git_repo_uri=f"https://github.com/{org}/space")
        for name, org in (("team-a", "Acme"), ("team-b", "acme"))
    ]
    monkeypatch.setenv("GBSERVER_MODE", "shared")
    assert [channel_state_key(row) for row in rows] == ["team-a", "team-b"]
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    assert channel_state_key(rows[0]) == channel_state_key(rows[1])


def test_the_project_channel_is_accepted_by_the_endpoints(published) -> None:
    """gb needs no configured accepted channel for the admin endpoints."""
    _step, _channel, _commit, settings = published
    with override_catalogue_settings(settings):
        assert channels_api._accepted("gb").name == "gb"


def test_startup_validation_names_the_bad_accepted_channel() -> None:
    bad = GBServerDeploymentSettings(
        accepted_channels=[
            {
                "name": "acme",
                "uri": "https://github.com/acme/channel.git",
                "keys": ["not-a-fingerprint"],
            }
        ]
    )
    with override_catalogue_settings(bad):
        with pytest.raises(click.UsageError, match="accepted_channels entry 'acme'"):
            _validate_accepted_channels("rest-server")
        with pytest.raises(click.UsageError, match="accepted_channels entry 'acme'"):
            _validate_accepted_channels("standalone")
        _validate_accepted_channels("create-spaces")  # does not use channels


def test_a_damaged_state_file_is_reported(published, tmp_path) -> None:
    """The endpoints answer with the file to repair."""
    _step, channel, _commit, settings = published
    app = FastAPI()
    app.mount("/channels", channels_api.channels_api)
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "is_super_admin", return_value=True),
    ):
        request = _fake_request()
        channels_api.refresh_channel(channel.name, request)
        cache = ChannelCache(Path(settings.catalogue_store_dir))
        (cache._channel_dir(channel.name) / "admission.json").write_text("{")
        with patch.object(channels_api, "_require_super_admin"):
            reply = TestClient(app).get(f"/channels/{channel.name}/status")
    assert reply.status_code == 500
    assert "admission.json" in reply.json()["detail"]
