#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A recipe's channel requirements and lock (CH-4).

A recipe's ``recipe.yaml`` may state, under ``steps:``, a version range for
each channel-qualified reference it uses; its ``<recipe-name>.lock.yaml``
pins those references exactly.  This covers parsing the requirements,
passing them and the lock entries to the channel pool's lookup when a
``space://steps/<channel>:<step>@<major>`` reference resolves, serving a
stored lock on a restart, and the endpoint ``gb recipe lock`` calls.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
import yaml
from fastapi import HTTPException
from libgbtest.catalogue import release_channel, release_step

from gbcommon.catalogue.lockfile import LockEntry, LockFile, dump_lock
from gbcommon.catalogue.signing import public_key_fingerprint
from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.api import channels as channels_api
from gbserver.catalogue import (
    CatalogueError,
    install_recipe,
    lock_from_record,
    lock_record,
    parse_recipe,
    read_recipe_lock,
)
from gbserver.catalogue.channel_cache import ChannelCache
from gbserver.catalogue.channel_pool import ChannelPool
from gbserver.catalogue.channels_config import (
    SpaceChannel,
    parse_accepted_channels,
)
from gbserver.catalogue.recipe import lock_file_name
from gbserver.catalogue.settings import override_catalogue_settings
from gbserver.types.deployment import GBServerDeploymentSettings

pytestmark = pytest.mark.standalone

STEP = "eval/score"
SPACE = "demo"


# ── the channel fixtures of test_channel_pool, over major 2 ─────────────────


def _step_repo(tmp_path: Path, versions=("2.3.0", "2.4.1")):
    """A step repo whose every release carries a bash implementation."""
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


def _publish(channel, step, spec):
    """Publish an index distributing ``step`` with the step spec."""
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


@pytest.fixture(name="subscribed")
def _subscribed(tmp_path: Path):
    """A channel offering 2.3.0 and 2.4.1, and a space subscribing to it.

    Returns the step repo, the channel, the settings that accept it and
    point the cache at the store, and the pool of the space.
    """
    step = _step_repo(tmp_path)
    channel = release_channel(tmp_path)
    _publish(channel, step, {"versions": ["2.3.0", "2.4.1"]})
    accepted = _accepted(channel, gate={"auto_admit": ">=2"})
    cache = ChannelCache(tmp_path / "store")
    cache.refresh(accepted, [accepted])
    cache.update_space(SPACE, channel.name)
    settings = GBServerDeploymentSettings(
        catalogue_store_dir=str(tmp_path / "store"),
        accepted_channels=[
            {
                "name": channel.name,
                "uri": channel.uri,
                "keys": [channel.fingerprint],
                "gate": {"auto_admit": ">=2"},
            }
        ],
    )
    pool = ChannelPool(SPACE, [SpaceChannel(name=channel.name)], cache)
    return step, channel, settings, pool


@pytest.fixture(autouse=True)
def _reset_space_uri():
    yield
    SpaceURI.set_channels(None)
    SpaceURI.set_recipe_channels({}, {})
    SpaceURI.set_baseuris(["file:"], {})


def _resolve(uri: str, env: str = "Bash"):
    """Resolve ``uri`` under an env class, as a build's targetstep does."""
    with SpaceURI.with_current_env_class_name(env):
        return URI.get_uri(uri)


def _marker(resolved) -> str:
    path = Path(urlparse(resolved.uri.geturl()).path)
    return (path / "marker.txt").read_text()


def _entry(pool, channel, version: str) -> LockEntry:
    """The lock entry of one release, resolved fresh from the pool."""
    hit = pool.lookup(channel.name, STEP, 2, f"=={version}")
    return LockEntry(
        version=hit.version,
        commit=hit.commit,
        content_hash=hit.content_hash,
        repository=hit.repository,
    )


def _base(subscribed):
    """The base_uris and channel pool in force, for a space URI resolution."""
    _step, channel, _settings, pool = subscribed
    base = channel.work.parent / "base"
    base.mkdir(exist_ok=True)
    SpaceURI.set_baseuris([base.as_uri()], {})
    SpaceURI.set_channels(pool)
    return channel


# ── requirement parsing ──────────────────────────────────────────────────────


def test_requirements_parse_and_default_to_empty():
    recipe = parse_recipe(
        {
            "name": "eval-smoke",
            "steps": {"acme:eval/score@2": ">=2.3,<3", "gb:train@1": "==1.0.0"},
        }
    )
    assert recipe.requirements == {
        "acme:eval/score@2": ">=2.3,<3",
        "gb:train@1": "==1.0.0",
    }
    # A recipe without steps: no requirements.
    plain = parse_recipe({"name": "plain"})
    assert plain.requirements == {}
    assert parse_recipe({"name": "plain"}).requirements == {}


@pytest.mark.parametrize(
    "steps",
    [
        {"eval/score@2": ">=2.3"},  # no channel namespace
        {"acme:eval/score": ">=2.3"},  # no major
        {"acme:eval/score@0": ">=2.3"},  # major below 1
        {"acme:Eval/score@2": ">=2.3"},  # step segment not lowercased
        {"acme:eval/score@2": "banana"},  # not a range
        {"acme:eval/score@2": ""},  # empty range
        {"acme:eval/score@2": 3},  # not text
    ],
)
def test_invalid_requirements_are_refused(steps):
    with pytest.raises(CatalogueError, match="recipe eval-smoke"):
        parse_recipe({"name": "eval-smoke", "steps": steps})


def test_steps_must_be_a_mapping():
    with pytest.raises(CatalogueError, match="steps must be a mapping"):
        parse_recipe({"name": "eval-smoke", "steps": ["acme:eval/score@2"]})


# ── the requirement and lock reach the channel lookup ───────────────────────


def test_the_requirement_narrows_the_resolution(subscribed):
    channel = _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    SpaceURI.set_recipe_channels({ref: ">=2.4"}, {})

    resolved = _resolve(f"space://steps/{ref}")

    # 2.3.0 is offered and admitted, but the requirement refuses it.
    assert _marker(resolved) == f"{STEP}:2.4.1"
    lineage = SpaceURI.catalogue_lineage(f"space://steps/{ref}")
    assert lineage["resolution"] == "channel"
    assert lineage["verified"] is True
    assert lineage["locked"] is False


def test_the_lock_pins_the_resolution(subscribed):
    _step, channel, _settings, pool = subscribed
    _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    SpaceURI.set_recipe_channels({}, {ref: _entry(pool, channel, "2.3.0")})

    resolved = _resolve(f"space://steps/{ref}")

    # The lock pins 2.3.0 even though 2.4.1 is the newest candidate.
    assert _marker(resolved) == f"{STEP}:2.3.0"
    lineage = SpaceURI.catalogue_lineage(f"space://steps/{ref}")
    assert lineage["locked"] is True
    assert lineage["verified"] is True


def test_the_lock_pins_the_resolution_inside_the_requirement(subscribed):
    _step, channel, _settings, pool = subscribed
    _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    # The requirement admits both candidates; the lock pins 2.3.0.
    SpaceURI.set_recipe_channels(
        {ref: ">=2.3,<3"}, {ref: _entry(pool, channel, "2.3.0")}
    )

    resolved = _resolve(f"space://steps/{ref}")

    assert _marker(resolved) == f"{STEP}:2.3.0"
    assert SpaceURI.catalogue_lineage(f"space://steps/{ref}")["locked"] is True


def test_a_lock_outside_the_requirement_is_refused(subscribed):
    _step, channel, _settings, pool = subscribed
    _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    # The requirement asks for 2.4.1, the lock pins 2.3.0: the lock no
    # longer wins over a contradictory requirement — it is refused, or it
    # would dodge the recipe's requirement.
    SpaceURI.set_recipe_channels({ref: ">=2.4"}, {ref: _entry(pool, channel, "2.3.0")})

    with pytest.raises(ValueError, match="outside the recipe's requirement") as refused:
        _resolve(f"space://steps/{ref}")
    assert "2.3.0" in str(refused.value)
    assert ">=2.4" in str(refused.value)
    assert "update the lock" in str(refused.value)


def test_a_reference_the_recipe_does_not_name_is_refused(subscribed):
    """A reference the build's recipe does not list under ``steps:`` is refused.

    Every channel reference a build uses must be listed under its recipe's
    ``steps:``; without this, a step added to the build.yaml and forgotten
    in the recipe.yaml would resolve freely, following the newest version.
    """
    channel = _base(subscribed)
    # A requirement for one reference does not admit another.
    SpaceURI.set_recipe_channels({f"{channel.name}:train/other@1": ">=2"}, {})

    with pytest.raises(ValueError, match="names no") as refused:
        _resolve(f"space://steps/{channel.name}:{STEP}@2")

    assert f"{channel.name}:{STEP}" in str(refused.value)
    assert "steps:" in str(refused.value)


def test_a_reference_without_a_major_cannot_dodge_the_recipe(subscribed):
    """A step the recipe constrains must be asked for by a named major.

    Without this, a build author writes ``space://steps/acme:eval/score``
    (no ``@2``) and resolves the newest admitted version of any major,
    ignoring both the recipe's requirement and its lock — exactly in the
    configuration where the recipe is trusted and the build is not.
    """
    channel = _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    SpaceURI.set_recipe_channels({ref: ">=2.3"}, {})

    with pytest.raises(ValueError, match="names no @<major>"):
        _resolve(f"space://steps/{channel.name}:{STEP}")


def test_a_major_the_recipe_does_not_name_cannot_dodge_it(subscribed):
    channel = _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    SpaceURI.set_recipe_channels({ref: ">=2.3"}, {})

    with pytest.raises(ValueError, match="not 3"):
        _resolve(f"space://steps/{channel.name}:{STEP}@3")


def test_a_reference_without_a_major_cannot_dodge_the_lock(subscribed):
    _step, channel, _settings, pool = subscribed
    _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    SpaceURI.set_recipe_channels({}, {ref: _entry(pool, channel, "2.3.0")})

    with pytest.raises(ValueError, match="names no @<major>"):
        _resolve(f"space://steps/{channel.name}:{STEP}")


# ── install_recipe: the requirements and the lock file ───────────────────────


def _recipe_dir(
    tmp_path: Path, channel, lock: LockFile = None, requirement: str = ">=2.3"
) -> Path:
    """A build directory whose recipe uses one channel step reference."""
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "recipe.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "chan-smoke",
                "steps": {f"{channel.name}:{STEP}@2": requirement},
            }
        )
    )
    if lock is not None:
        (build_dir / lock_file_name("chan-smoke")).write_text(dump_lock(lock))
    return build_dir


def test_install_recipe_reads_the_requirements_and_the_lock_file(subscribed, tmp_path):
    _step, channel, settings, pool = subscribed
    _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    # The lock file pins 2.3.0, which the requirement admits: the lock
    # wins over the newer 2.4.1, as it does for a direct lookup.
    build_dir = _recipe_dir(
        tmp_path, channel, LockFile(steps={ref: _entry(pool, channel, "2.3.0")})
    )

    with override_catalogue_settings(settings):
        recipe = install_recipe(build_dir)

    assert recipe.requirements == {ref: ">=2.3"}
    resolved = _resolve(f"space://steps/{ref}")
    assert _marker(resolved) == f"{STEP}:2.3.0"
    assert SpaceURI.catalogue_lineage(f"space://steps/{ref}")["locked"] is True


def test_a_restart_serves_the_stored_lock_not_the_archives(subscribed, tmp_path):
    """A restart uses the stored lock record, never the archive's file."""
    _step, channel, settings, pool = subscribed
    _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    # The archive's lock file pins 2.3.0; the record the first run stored
    # pins 2.4.1.  The stored record is served.
    build_dir = _recipe_dir(
        tmp_path, channel, LockFile(steps={ref: _entry(pool, channel, "2.3.0")})
    )
    stored = _entry(pool, channel, "2.4.1")
    recorded = lock_record(LockFile(steps={ref: stored}))

    with override_catalogue_settings(settings):
        install_recipe(build_dir, recorded_lock=recorded)

    resolved = _resolve(f"space://steps/{ref}")
    assert _marker(resolved) == f"{STEP}:2.4.1"
    # The record round-trips through the lock format.
    assert lock_from_record(recorded).steps[ref] == stored


def test_a_build_without_a_recipe_clears_the_channel_pins(subscribed, tmp_path):
    channel = _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    SpaceURI.set_recipe_channels({ref: ">=2.4"}, {})
    empty = tmp_path / "empty"
    empty.mkdir()

    with override_catalogue_settings(GBServerDeploymentSettings()):
        assert install_recipe(empty) is None

    assert SpaceURI.current_recipe_channels() == ({}, {})
    # Without the requirement, the newest candidate wins again.
    assert _marker(_resolve(f"space://steps/{ref}")) == f"{STEP}:2.4.1"


def test_read_recipe_lock(tmp_path):
    assert read_recipe_lock(tmp_path, "chan-smoke").steps == {}
    entry = LockEntry(
        version="2.3.0",
        commit="a" * 40,
        content_hash="sha256:" + "b" * 64,
        repository="git+file:///repo",
    )
    path = tmp_path / lock_file_name("chan-smoke")
    path.write_text(dump_lock(LockFile(steps={f"acme:{STEP}@2": entry})))
    assert read_recipe_lock(tmp_path, "chan-smoke").steps == {f"acme:{STEP}@2": entry}
    path.write_text("version: 7\nsteps: {}\n")
    with pytest.raises(CatalogueError, match="recipe chan-smoke"):
        read_recipe_lock(tmp_path, "chan-smoke")


def test_a_malformed_lock_file_fails_the_build(subscribed, tmp_path):
    _step, channel, settings, _pool = subscribed
    _base(subscribed)
    build_dir = _recipe_dir(tmp_path, channel)
    (build_dir / lock_file_name("chan-smoke")).write_text("steps: {bad\n")

    with override_catalogue_settings(settings):
        with pytest.raises(CatalogueError, match="recipe chan-smoke"):
            install_recipe(build_dir)


def test_a_lock_outside_the_requirement_fails_the_build(subscribed, tmp_path):
    _step, channel, settings, pool = subscribed
    _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    # The requirement asks for 2.4.1, the lock file pins 2.3.0: the build
    # is refused, or its lock would dodge the recipe's requirement.
    build_dir = _recipe_dir(
        tmp_path,
        channel,
        LockFile(steps={ref: _entry(pool, channel, "2.3.0")}),
        requirement=">=2.4",
    )

    with override_catalogue_settings(settings):
        with pytest.raises(
            CatalogueError, match="outside the recipe's requirement"
        ) as refused:
            install_recipe(build_dir)
    assert "update the lock" in str(refused.value)


def test_a_lock_entry_the_recipe_does_not_name_fails_the_build(subscribed, tmp_path):
    _step, channel, settings, pool = subscribed
    _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    stranger = f"{channel.name}:train/other@1"
    # The lock pins a reference the recipe's steps: does not name: the
    # build is refused — the recipe has a steps: section, so its lock may
    # pin only the references it names.
    build_dir = _recipe_dir(
        tmp_path,
        channel,
        LockFile(
            steps={
                ref: _entry(pool, channel, "2.4.1"),
                stranger: LockEntry(
                    version="1.0.0",
                    commit="0" * 40,
                    content_hash="sha256:" + "0" * 64,
                    repository=_step.uri,
                ),
            }
        ),
    )

    with override_catalogue_settings(settings):
        with pytest.raises(CatalogueError, match="does not name") as refused:
            install_recipe(build_dir)
    assert stranger in str(refused.value)
    assert "update the lock" in str(refused.value)


# ── the order of the calls: the space and the build's recipe ─────────────────


def _withdrawn_lock_build(subscribed, tmp_path):
    """A build directory whose recipe locks a version since withdrawn.

    The lock pins 2.3.0 — resolved fresh from the pool, before the
    withdrawal — and the channel's admin then withdraws it (a security
    hold; a withdrawn version never comes back), the way demo scenario 22
    does.  Returns the build directory and the reference the lock pins.
    """
    _step, channel, settings, pool = subscribed
    ref = f"{channel.name}:{STEP}@2"
    build_dir = _recipe_dir(
        tmp_path, channel, LockFile(steps={ref: _entry(pool, channel, "2.3.0")})
    )
    pool.cache.withdraw(
        channel.name, STEP, "2.3.0", "test withdrawal: the major is held back"
    )
    return build_dir, ref


def test_space_setup_then_recipe_names_the_withdrawal(subscribed, tmp_path):
    """The real order of the validate path: the space, then the recipe.

    A space is constructed first (``Space.__init__`` sets its base_uris,
    catalogues and channels), then ``Build.__init__`` runs
    ``install_recipe``; the step lookup that follows must resolve through
    the lock and refuse the build naming the withdrawal.
    """
    _step, channel, settings, _pool = subscribed
    build_dir, ref = _withdrawn_lock_build(subscribed, tmp_path)
    _base(subscribed)

    with override_catalogue_settings(settings):
        install_recipe(build_dir)

    with pytest.raises(
        ValueError, match=r"the locked eval/score 2\.3\.0 is withdrawn"
    ) as refused:
        _resolve(f"space://steps/{ref}")
    assert "test withdrawal: the major is held back" in str(refused.value)


def test_recipe_then_space_setup_keeps_the_lock(subscribed, tmp_path):
    """A space set up after the recipe must not wipe its requirements and lock.

    The recipe's channel pins are the build's, not the space's: a space
    (re)constructed on the thread after ``install_recipe`` ran used to
    clear them (``set_baseuris`` reset ``recipe_requirements`` and
    ``recipe_lock``), so the locked step resolved freely — its withdrawn
    version reported as a plain "no candidate" (or worse, a newer admitted
    version resolved silently) instead of naming the withdrawal.
    """
    _step, channel, settings, _pool = subscribed
    build_dir, ref = _withdrawn_lock_build(subscribed, tmp_path)

    with override_catalogue_settings(settings):
        install_recipe(build_dir)
    # The space is set up only now, after the recipe was installed.
    _base(subscribed)

    with pytest.raises(
        ValueError, match=r"the locked eval/score 2\.3\.0 is withdrawn"
    ) as refused:
        _resolve(f"space://steps/{ref}")
    assert "test withdrawal: the major is held back" in str(refused.value)


# ── the build scope: a recipe must not outlive its build ─────────────────────


def test_the_build_scope_starts_with_no_recipe(subscribed):
    """The scope clears whatever a previous build left on the thread."""
    channel = _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"
    SpaceURI.set_recipe_channels({ref: "==2.3.0"}, {})

    with SpaceURI.build_recipe_scope():
        assert SpaceURI.current_recipe_channels() == ({}, {})


def test_the_build_scope_clears_the_recipe_when_the_build_ends(subscribed):
    """A resolution after the scope cannot inherit the finished build's recipe.

    ``set_baseuris`` must not clear the recipe (a space set up after the
    recipe is a live build's, see the recipe-then-space test above), so the
    guard is the scope the server's build entry points run in: when the
    build is done, the scope removes its recipe, and code that later
    resolves a channel step on the same thread (a future endpoint outside
    a Build) resolves freely instead of silently applying the finished
    build's requirement or lock.
    """
    channel = _base(subscribed)
    ref = f"{channel.name}:{STEP}@2"

    with SpaceURI.build_recipe_scope():
        SpaceURI.set_recipe_channels({ref: "==2.3.0"}, {})
        assert _marker(_resolve(f"space://steps/{ref}")) == f"{STEP}:2.3.0"

    assert SpaceURI.current_recipe_channels() == ({}, {})
    # Without the recipe, the newest candidate wins again.
    assert _marker(_resolve(f"space://steps/{ref}")) == f"{STEP}:2.4.1"


def test_the_build_scope_covers_the_recipe_then_space_order(subscribed, tmp_path):
    """Inside the scope, a space set up after the recipe keeps its lock.

    The scope ends with the build, not with the space: a second Space
    constructed mid-build (set_baseuris) still leaves the build's lock in
    force, and the withdrawal it pins is still named.
    """
    _step, channel, settings, _pool = subscribed
    build_dir, ref = _withdrawn_lock_build(subscribed, tmp_path)

    with override_catalogue_settings(settings):
        with SpaceURI.build_recipe_scope():
            install_recipe(build_dir)
            # The space is set up only now, after the recipe was installed.
            _base(subscribed)
            with pytest.raises(
                ValueError, match=r"the locked eval/score 2\.3\.0 is withdrawn"
            ):
                _resolve(f"space://steps/{ref}")

    assert SpaceURI.current_recipe_channels() == ({}, {})


# ── the endpoint ``gb recipe lock`` calls ────────────────────────────────────


def _fake_request(login: str = "member") -> SimpleNamespace:
    return SimpleNamespace(
        state=SimpleNamespace(
            data={"user": SimpleNamespace(login=login, email=f"{login}@example.com")}
        )
    )


@pytest.fixture(name="as_member")
def _as_member():
    """Patch the endpoint module's access checks and storage to admit a member."""
    storage = SimpleNamespace(
        space_storage=SimpleNamespace(
            get_by_name=lambda name: SimpleNamespace(name=name, git_repo_uri="")
        )
    )
    patchers = [
        patch.object(channels_api, "is_super_admin", return_value=False),
        patch.object(channels_api, "is_space_admin", return_value=False),
        patch.object(channels_api, "space_access_check", return_value=True),
        patch.object(channels_api, "get_admin_storage", return_value=storage),
    ]
    for patcher in patchers:
        patcher.start()
    yield
    for patcher in patchers:
        patcher.stop()


def _request(channel, requirement: str = ">=2.4") -> channels_api.RecipeLockRequest:
    return channels_api.RecipeLockRequest(
        name="chan-smoke", steps={f"{channel.name}:{STEP}@2": requirement}
    )


def test_recipe_lock_endpoint_resolves_each_reference(subscribed, as_member):
    step, channel, settings, _pool = subscribed
    request = _fake_request()
    with (
        override_catalogue_settings(settings),
        patch.object(
            channels_api,
            "_space_subscriptions",
            return_value=[SpaceChannel(name=channel.name)],
        ),
    ):
        result = channels_api.resolve_recipe_lock(SPACE, _request(channel), request)

    assert result.space == SPACE
    assert result.recipe == "chan-smoke"
    (resolved,) = result.steps.values()
    assert resolved.version == "2.4.1"
    assert len(resolved.commit) == 40
    assert resolved.content_hash.startswith("sha256:")
    assert resolved.repository == step.uri


def test_recipe_lock_endpoint_honours_the_requirement(subscribed, as_member):
    _step, channel, settings, _pool = subscribed
    with (
        override_catalogue_settings(settings),
        patch.object(
            channels_api,
            "_space_subscriptions",
            return_value=[SpaceChannel(name=channel.name)],
        ),
    ):
        result = channels_api.resolve_recipe_lock(
            SPACE, _request(channel, requirement="==2.3.0"), _fake_request()
        )

    assert result.steps[f"{channel.name}:{STEP}@2"].version == "2.3.0"


def test_recipe_lock_endpoint_refuses_an_unsubscribed_channel(subscribed, as_member):
    _step, channel, settings, _pool = subscribed
    request = channels_api.RecipeLockRequest(
        name="chan-smoke", steps={f"other:{STEP}@2": ">=2"}
    )
    with (
        override_catalogue_settings(settings),
        patch.object(
            channels_api,
            "_space_subscriptions",
            return_value=[SpaceChannel(name=channel.name)],
        ),
    ):
        with pytest.raises(HTTPException, match="subscribes to no channel"):
            channels_api.resolve_recipe_lock(SPACE, request, _fake_request())


def test_recipe_lock_endpoint_refuses_a_malformed_reference(subscribed, as_member):
    _step, _channel, settings, _pool = subscribed
    request = channels_api.RecipeLockRequest(
        name="chan-smoke", steps={f"{STEP}@2": ">=2"}
    )
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "_space_subscriptions", return_value=[]),
    ):
        with pytest.raises(HTTPException, match="must be"):
            channels_api.resolve_recipe_lock(SPACE, request, _fake_request())


def test_recipe_lock_endpoint_needs_a_member(subscribed):
    _step, channel, settings, _pool = subscribed
    storage = SimpleNamespace(
        space_storage=SimpleNamespace(
            get_by_name=lambda name: SimpleNamespace(name=name, git_repo_uri="")
        )
    )
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "is_super_admin", return_value=False),
        patch.object(channels_api, "is_space_admin", return_value=False),
        patch.object(channels_api, "space_access_check", return_value=False),
        patch.object(channels_api, "get_admin_storage", return_value=storage),
    ):
        with pytest.raises(HTTPException, match="Membership of space"):
            channels_api.resolve_recipe_lock(SPACE, _request(channel), _fake_request())


def test_recipe_lock_endpoint_needs_an_existing_space(subscribed, as_member):
    _step, channel, settings, _pool = subscribed
    storage = SimpleNamespace(
        space_storage=SimpleNamespace(get_by_name=lambda name: None)
    )
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "get_admin_storage", return_value=storage),
    ):
        with pytest.raises(HTTPException, match="not found"):
            channels_api.resolve_recipe_lock(
                "nosuch", _request(channel), _fake_request()
            )


class _StubPool:
    """A channel pool whose every lookup succeeds (cap testing only)."""

    def __init__(self, space, accepted, cache, **kwargs):
        pass

    def lookup(self, channel, step, major, requirement=None, locked=None):
        return SimpleNamespace(
            version="2.4.1",
            commit="c" * 40,
            content_hash="sha256:" + "0" * 64,
            repository="git+file:///repo",
        )


def test_recipe_lock_endpoint_caps_the_references(subscribed, as_member):
    """At most MAX_RECIPE_LOCK_STEPS references resolve per call.

    Each reference runs a full channel pool lookup, so an unbounded request
    would turn one cheap authenticated call into unbounded server load.
    """
    _step, channel, settings, _pool = subscribed
    cap = channels_api.MAX_RECIPE_LOCK_STEPS
    at_cap = {f"acme:step-{index}@1": ">=2" for index in range(cap)}
    over = {f"acme:step-{index}@1": ">=2" for index in range(cap + 1)}
    with (
        override_catalogue_settings(settings),
        patch.object(channels_api, "_space_subscriptions", return_value=[]),
        patch.object(channels_api, "ChannelPool", _StubPool),
    ):
        result = channels_api.resolve_recipe_lock(
            SPACE,
            channels_api.RecipeLockRequest(name="chan-smoke", steps=at_cap),
            _fake_request(),
        )
        assert len(result.steps) == cap

        with pytest.raises(HTTPException, match="at most 200 channel steps"):
            channels_api.resolve_recipe_lock(
                SPACE,
                channels_api.RecipeLockRequest(name="chan-smoke", steps=over),
                _fake_request(),
            )
