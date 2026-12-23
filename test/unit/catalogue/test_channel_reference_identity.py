#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The identity of a channel reference: one key, one lineage record (U-3).

A channel reference may be spelled with a template, an upper-cased scheme
or an empty fragment; the resolver normalizes every spelling to one
canonical key and records the step's lineage, directory, template and
tree root under it, and the target step reads them back through the same
key.  This also covers the major a reference must name outside a recipe
(U-16) and the refusal to dodge a step the channel serves by falling back
to a shorter name (U-17).
"""

import io
import zipfile
from base64 import b64encode
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

import pytest
import yaml
from libgbtest.catalogue import release_channel, release_step

from gbcommon.catalogue.signing import public_key_fingerprint
from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.buildrunner.validation import BuildValidation
from gbserver.catalogue.channel_cache import ChannelCache
from gbserver.catalogue.channel_pool import ChannelPool
from gbserver.catalogue.channels_config import (
    SpaceChannel,
    parse_accepted_channels,
)
from gbserver.catalogue.settings import override_catalogue_settings
from gbserver.types.deployment import GBServerDeploymentSettings
from gbserver.types.spaceconfig import (
    SpaceConfig,
    SpaceSecretManagerConfig,
)

pytestmark = pytest.mark.standalone

STEP = "eval/score"
SPACE = "chankey"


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
                    "inputs": {"allow_unknown": True},
                    "environment_configs": {
                        "Bash": {
                            "launchers": {
                                "score": {
                                    "type": "nohup",
                                    "monitors": ["log_monitor"],
                                }
                            },
                            "monitors": {
                                "log_monitor": {"ref": "space://monitors/bash"}
                            },
                        }
                    },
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
    URI._thread_local.space_config = {}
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


def _base(subscribed, tmp_path: Path):
    """The base_uris and channel pool in force, for a space URI resolution."""
    _step, channel, _settings, pool = subscribed
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    SpaceURI.set_baseuris([base.as_uri()], {})
    SpaceURI.set_channels(pool)
    return channel


# ── U-3: one canonical key for every spelling of a reference ─────────────────


def test_the_canonical_key_of_every_spelling_is_the_plain_reference(subscribed):
    """Templates, case and empty fragments normalize to the one key."""
    _step, channel, _settings, _pool = subscribed
    plain = f"space://steps/{channel.name}:{STEP}@2"

    assert SpaceURI.channel_reference_key(plain) == plain
    assert (
        SpaceURI.channel_reference_key(f"SPACE://steps/{channel.name}:{STEP}@2")
        == plain
    )
    assert (
        SpaceURI.channel_reference_key(f"space://steps/{channel.name}:{STEP}@2#")
        == plain
    )
    assert (
        SpaceURI.channel_reference_key(f"space://steps/{channel.name}:{STEP}@2?")
        == plain
    )
    assert (
        SpaceURI.channel_reference_key(f" space://steps/{channel.name}:{STEP}@2")
        == plain
    )


def test_a_templated_reference_reads_the_channel_lineage(subscribed, tmp_path):
    """A templated reference resolves and records lineage under its key.

    Before the canonical key, the resolver recorded the lineage of a
    templated reference under the rendered URI while the target step
    looked it up under the template text: no lineage, no channel record,
    no config validation, and the withdrawal search found nothing.
    """
    _step, channel, _settings, _pool = subscribed
    _base(subscribed, tmp_path)
    plain = f"space://steps/{channel.name}:{STEP}@2"
    templated = "space://steps/{{ space.variables.ch }}:" + STEP + "@2"
    URI.set_space_config(
        SpaceConfig(
            name=SPACE,
            secret_manager=SpaceSecretManagerConfig(type="local", config={}),
            variables={"ch": channel.name},
        )
    )

    resolved = _resolve(templated)

    assert _marker(resolved) == f"{STEP}:2.4.1"
    key = SpaceURI.channel_reference_key(templated)
    assert key == plain
    lineage = SpaceURI.catalogue_lineage(key)
    assert lineage is not None, "the templated reference lost its lineage"
    assert lineage["resolution"] == "channel"
    assert lineage["version"] == "2.4.1"
    # The step directory (the definition the config validation reads) and
    # the tree root (the shared files) are recorded under the same key.
    assert SpaceURI.catalogue_step_dir(key) is not None
    assert SpaceURI.catalogue_root(key) is not None


@pytest.mark.parametrize(
    "spelling",
    [
        "SPACE://steps/{channel}:{step}@2",
        "space://steps/{channel}:{step}@2#",
        "space://steps/{channel}:{step}@2?",
        " space://steps/{channel}:{step}@2",
    ],
)
def test_every_spelling_resolves_with_lineage(subscribed, tmp_path, spelling):
    """A differently spelled reference resolves and records its lineage."""
    _step, channel, _settings, _pool = subscribed
    _base(subscribed, tmp_path)
    text = spelling.format(channel=channel.name, step=STEP)

    resolved = _resolve(text)

    assert _marker(resolved) == f"{STEP}:2.4.1"
    key = SpaceURI.channel_reference_key(text)
    assert key == f"space://steps/{channel.name}:{STEP}@2"
    assert SpaceURI.catalogue_lineage(key) is not None
    assert SpaceURI.catalogue_step_dir(key) is not None


def test_a_reference_that_names_no_channel_has_no_key(subscribed):
    """Only a channel-qualified steps reference has a canonical key."""
    _step, channel, _settings, _pool = subscribed
    assert SpaceURI.channel_reference_key("space://steps/command") is None
    assert SpaceURI.channel_reference_key("space://environments/bash") is None
    assert SpaceURI.channel_reference_key("file:///tmp/step") is None
    assert SpaceURI.channel_reference_key("") is None
    assert SpaceURI.channel_reference_key(None) is None


# ── U-16: a reference outside a recipe names its major ───────────────────────


def test_a_reference_without_a_major_is_refused_outside_a_recipe(subscribed, tmp_path):
    """A channel reference without ``@<major>`` is refused, with the form."""
    _step, channel, _settings, _pool = subscribed
    _base(subscribed, tmp_path)

    with pytest.raises(ValueError, match="names no @<major>") as refused:
        _resolve(f"space://steps/{channel.name}:{STEP}")

    assert f"space://steps/{channel.name}:{STEP}@<major>" in str(refused.value)


def test_a_reference_without_a_major_inside_a_recipe_keeps_its_message(
    subscribed, tmp_path
):
    """A recipe that constrains the step refuses the reference itself."""
    _step, channel, _settings, _pool = subscribed
    _base(subscribed, tmp_path)
    ref = f"{channel.name}:{STEP}@2"
    SpaceURI.set_recipe_channels({ref: ">=2.3"}, {})

    with pytest.raises(ValueError, match="the build's recipe constrains it"):
        _resolve(f"space://steps/{channel.name}:{STEP}")


# ── U-17: a shorter name is tried only when the channel has no such step ─────


def _two_step_channel(tmp_path: Path):
    """A channel serving ``score`` and ``score/sub``, both at 1.0.0.

    The ``score`` implementation holds a ``sub`` file, so falling back to
    the shorter name would serve that file as the step's own sub-asset.
    """
    for part in ("a", "b", "c"):
        (tmp_path / part).mkdir(exist_ok=True)
    score = release_step(tmp_path / "a", step="score", versions=())
    sub = release_step(tmp_path / "b", step="score/sub", versions=())
    for released in (score, sub):
        impl = released.work / released.step / "bash-v1"
        impl.mkdir(parents=True, exist_ok=True)
        (impl / "step.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": released.step.rsplit("/", 1)[-1],
                    "version": "v1",
                    "type": "custom",
                    "implements": f"{released.step}@1",
                    "environment_configs": {"Bash": {}},
                }
            )
        )
        (impl / "marker.txt").write_text(f"{released.step}:1.0.0")
        released.release("1.0.0")
    # A sub-asset of the shorter name, reachable only through a wrong
    # fallback.
    (score.work / "score" / "bash-v1" / "sub").write_text("not a step")
    channel = release_channel(tmp_path / "c")
    channel.publish(
        channel.index(
            [
                score.repository_entry(steps={"score": {"versions": ["1.0.0"]}}),
                sub.repository_entry(steps={"score/sub": {"versions": ["1.0.0"]}}),
            ]
        ),
        keys={
            public_key_fingerprint(score.public_key.read_bytes()): score.public_key,
            public_key_fingerprint(sub.public_key.read_bytes()): sub.public_key,
        },
    )
    accepted = _accepted(channel, gate={"auto_admit": ">=1"})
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
                "gate": {"auto_admit": ">=1"},
            }
        ],
    )
    pool = ChannelPool(SPACE, [SpaceChannel(name=channel.name)], cache)
    return channel, settings, pool, cache


def test_a_withdrawn_longer_name_is_not_dodged_by_a_shorter_one(tmp_path):
    """A step that exists but is withdrawn is not dodged by a shorter name.

    The channel serves ``score/sub`` (withdrawn) and ``score``; a
    reference to ``score/sub`` whose lookup fails must be refused, never
    resolved as ``score`` with the rest of the name as its sub-asset.
    Before the fix, the fallback to a shorter name ran after any lookup
    error, so this reference resolved the ``sub`` file of the ``score``
    step.
    """
    channel, settings, pool, cache = _two_step_channel(tmp_path)
    base = tmp_path / "base"
    base.mkdir()
    SpaceURI.set_baseuris([base.as_uri()], {})
    SpaceURI.set_channels(pool)
    cache.withdraw(channel.name, "score/sub", "1.0.0", "held back for a fix")

    with pytest.raises(ValueError) as refused:
        with override_catalogue_settings(settings):
            _resolve(f"space://steps/{channel.name}:score/sub")

    assert "score/sub" in str(refused.value)


def test_a_step_the_channel_does_not_serve_is_reported_by_its_name(tmp_path):
    """A name the channel serves no step of is reported, not dodged.

    The channel serves ``score`` but not ``score/x``; the reference is
    refused naming ``score/x``, never resolved as ``score`` plus a
    sub-asset ``x``.
    """
    channel, settings, pool, _cache = _two_step_channel(tmp_path)
    base = tmp_path / "base"
    base.mkdir()
    SpaceURI.set_baseuris([base.as_uri()], {})
    SpaceURI.set_channels(pool)

    with pytest.raises(ValueError) as refused:
        with override_catalogue_settings(settings):
            _resolve(f"space://steps/{channel.name}:score/x@1")

    assert "score/x" in str(refused.value)


# ── U-3: a reference that names a channel but lost its lineage fails the build


def _channel_space_dir(tmp_path: Path, channel, variables=None) -> Path:
    """A space directory subscribing to ``channel``."""
    space_dir = tmp_path / "space"
    space_dir.mkdir(exist_ok=True)
    space = {
        "name": SPACE,
        "secret_manager": {"type": "local", "config": {}},
        "channels": [{"name": channel.name}],
    }
    if variables:
        space["variables"] = variables
    (space_dir / "space.yaml").write_text(yaml.safe_dump(space))
    return space_dir


def _channel_build_dir(tmp_path: Path, ref: str) -> Path:
    """A one-target build whose only step is the channel reference ``ref``."""
    build_dir = tmp_path / "cbuild"
    build_dir.mkdir(exist_ok=True)
    (build_dir / "environment.yaml").write_text("name: e\ntype: Bash\nconfig: {}\n")
    (build_dir / "build.yaml").write_text(
        yaml.safe_dump(
            {
                "granite.build": {
                    "name": "chan-build",
                    "targets": {
                        "t": {
                            "environment_uri": "file:.",
                            "steps": [{"step_uri": ref}],
                        }
                    },
                }
            }
        )
    )
    return build_dir


def _channel_build(subscribed, tmp_path: Path, ref: str, variables=None):
    """Create the Build of ``ref`` against the channel space."""
    from gbserver.build.build import Build
    from gbserver.build.space import Space

    _step, channel, settings, _pool = subscribed
    space_dir = _channel_space_dir(tmp_path, channel, variables)
    build_dir = _channel_build_dir(tmp_path, ref)
    with override_catalogue_settings(settings):
        return Build(
            build_dir=build_dir,
            space=Space(space_dir.resolve().as_uri()),
            workspace_dir=tmp_path / "ws",
        )


def test_a_channel_reference_without_lineage_fails_the_build(subscribed, tmp_path):
    """A reference that names a channel but resolved without lineage fails.

    If the lineage record is lost (the mismatch this file's other tests
    pin down), the build fails naming the reference, instead of running
    the step with no channel record, no config validation and no
    withdrawal listing.
    """
    _step, channel, _settings, _pool = subscribed
    ref = f"space://steps/{channel.name}:{STEP}@2"

    with patch.object(SpaceURI, "catalogue_lineage", return_value=None):
        with pytest.raises(ValueError) as refused:
            _channel_build(subscribed, tmp_path, ref)
    # The refusal sits in the wrapped cause chain of the creation failure.
    messages = ""
    current = refused.value
    while current is not None:
        messages += str(current)
        current = current.__cause__
    assert "resolved without channel lineage" in messages
    assert ref in messages


def test_a_templated_channel_reference_builds_with_its_definition(subscribed, tmp_path):
    """A build written with a templated reference validates the step's config.

    The step's definition (and with it the config validation, the
    ``GB_CONFIG_*`` values and the shared files) is found through the
    canonical key, also for a templated reference.
    """
    _step, channel, _settings, _pool = subscribed
    templated = "space://steps/{{ space.variables.ch }}:" + STEP + "@2"

    build = _channel_build(
        subscribed, tmp_path, templated, variables={"ch": channel.name}
    )

    targetstep = build.targets["t"].targetsteps[0]
    assert targetstep.catalogue_lineage is not None
    assert targetstep.catalogue_lineage["resolution"] == "channel"
    assert targetstep.catalogue_definition is not None
    assert build.val_errors.is_valid(), str(build.val_errors)


# ── U-10: a recipe without a lock warns; a mismatched lock name is refused ────


def test_a_lock_file_with_a_mismatched_name_is_refused(subscribed, tmp_path):
    """A ``*.lock.yaml`` the recipe's name does not select is refused.

    The message names the lock file and the name the recipe expects, so a
    renamed recipe or a copied lock file is not silently ignored (which
    would resolve the build unlocked while looking locked).
    """
    _step, channel, settings, _pool = subscribed
    build_dir = _channel_build_dir(tmp_path, f"space://steps/{channel.name}:{STEP}@2")
    (build_dir / "recipe.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "chan-smoke",
                "steps": {f"{channel.name}:{STEP}@2": ">=2.3"},
            }
        )
    )
    (build_dir / "renamed.lock.yaml").write_text("version: 1\nsteps: {}\n")

    from gbserver.catalogue import install_recipe

    with pytest.raises(ValueError) as refused:
        with override_catalogue_settings(settings):
            install_recipe(build_dir)

    assert "renamed.lock.yaml" in str(refused.value)
    assert "chan-smoke" in str(refused.value)
    assert "chan-smoke.lock.yaml" in str(refused.value)

    # A lock file of another tool is not a recipe lock.
    (build_dir / "renamed.lock.yaml").write_text("packages: [a, b]\n")
    with override_catalogue_settings(settings):
        assert install_recipe(build_dir) is not None


def test_a_recipe_without_a_lock_names_its_unlocked_references(subscribed, tmp_path):
    """A recipe without a lock reports the references it does not pin.

    The build still runs: the unlocked references are a validation
    warning, not an error.
    """
    _step, channel, _settings, _pool = subscribed
    ref = f"{channel.name}:{STEP}@2"
    build_dir = _channel_build_dir(tmp_path, f"space://steps/{channel.name}:{STEP}@2")
    (build_dir / "recipe.yaml").write_text(
        yaml.safe_dump({"name": "chan-smoke", "steps": {ref: ">=2.3"}})
    )

    build = _channel_build(subscribed, tmp_path, f"space://steps/{ref}")

    assert build.val_errors.is_valid(), str(build.val_errors)
    warnings = [str(w.warning) for w in build.val_errors.warnings]
    assert any(
        "has no lock for" in warning and ref in warning for warning in warnings
    ), warnings

    # ``gb build validate`` and ``gb build start`` show the validation response.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in build_dir.iterdir():
            archive.write(path, path.name)
    _step, _channel, settings, _pool = subscribed
    with override_catalogue_settings(settings):
        errors = BuildValidation.validate_build_archive(
            build_archive=b64encode(buffer.getvalue()).decode(),
            username="someone",
            space_uri=(tmp_path / "space").resolve().as_uri(),
        )
    assert errors.is_valid(), str(errors)
    assert ["has no lock for" in w.warning for w in errors.warnings] == [True]


def test_a_failure_reason_keeps_the_explanation() -> None:
    """The reason a build stores is the message, not the error underneath."""
    from gbserver.catalogue.errors import NoSuchStep
    from gbserver.utils.errors import simple_unwrap_errors
    from gbserver.utils.unwrap_errors import format_failure_reason

    try:
        try:
            try:
                raise KeyError("eval/scor")
            except KeyError as exc:
                raise NoSuchStep("acme", "the channel has no step") from exc
        except ValueError as exc:
            raise ValueError("Build failed on creation") from exc
    except ValueError as exc:
        error = exc
    assert format_failure_reason(error) == "value error: acme: the channel has no step"
    assert simple_unwrap_errors(error) == "NoSuchStep: acme: the channel has no step"
