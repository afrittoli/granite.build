#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A space.yaml ``catalogues:`` list reaches step resolution only when enabled."""

import logging
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml
from libgbtest.catalogue import release_catalogue

from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.build.space import Space
from gbserver.catalogue import override_catalogue_settings
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings


def _space_dir(tmp_path: Path, catalogues) -> Path:
    space = tmp_path / "space"
    (space / "steps" / "local-step").mkdir(parents=True)
    (space / "steps" / "local-step" / "step.yaml").write_text(
        yaml.safe_dump({"name": "local-step", "environment_configs": {"Bash": {}}})
    )
    (space / "space.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "cat-space",
                "secret_manager": {"type": "local", "config": {}},
                "catalogues": catalogues,
            }
        )
    )
    return space


def _settings(tmp_path: Path, released, **kwargs) -> GBServerDeploymentSettings:
    return GBServerDeploymentSettings(
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(name="ci", public_key_file=str(released.public_key))
        ],
        catalogue_record_sources=[released.record_sources()],
        **kwargs,
    )


def _resolve(uri: str) -> Path:
    with SpaceURI.with_current_env_class_name("Bash"):
        return Path(urlparse(URI.get_uri(uri).uri.geturl()).path)


def test_catalogues_are_ignored_with_a_warning_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("GB_HOME", str(tmp_path / "gbhome"))
    released = release_catalogue(tmp_path)
    space = _space_dir(tmp_path, [released.entry("acme")])
    records = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    logging.getLogger("gbserver.build.space").addHandler(handler)
    try:
        with override_catalogue_settings(_settings(tmp_path, released)):
            Space(f"file://{space}")
    finally:
        logging.getLogger("gbserver.build.space").removeHandler(handler)
    assert any("catalogues_enabled" in r.getMessage() for r in records)
    assert getattr(SpaceURI._thread_local, "catalogues", None) is None
    assert not (tmp_path / "store").exists()


def test_enabled_space_pins_its_catalogues(tmp_path, monkeypatch):
    monkeypatch.setenv("GB_HOME", str(tmp_path / "gbhome"))
    released = release_catalogue(tmp_path)
    space = _space_dir(tmp_path, [released.entry("acme")])
    with override_catalogue_settings(
        _settings(tmp_path, released, catalogues_enabled=True)
    ):
        Space(f"file://{space}")
        path = _resolve("space://steps/acme-eval:eval/toy-accuracy")
        assert str(tmp_path / "store") in str(path)
        # steps the space ships still resolve as before
        assert _resolve("space://steps/local-step") == space / "steps" / "local-step"


def test_space_without_catalogues_clears_the_previous_ones(tmp_path, monkeypatch):
    monkeypatch.setenv("GB_HOME", str(tmp_path / "gbhome"))
    released = release_catalogue(tmp_path)
    with override_catalogue_settings(
        _settings(tmp_path, released, catalogues_enabled=True)
    ):
        Space(f"file://{_space_dir(tmp_path, [released.entry('acme')])}")
        assert SpaceURI._thread_local.catalogues is not None
        plain = tmp_path / "plain"
        plain.mkdir()
        (plain / "space.yaml").write_text(
            yaml.safe_dump(
                {"name": "p", "secret_manager": {"type": "local", "config": {}}}
            )
        )
        Space(f"file://{plain}")
        assert SpaceURI._thread_local.catalogues is None


def test_unusable_pin_fails_the_space_load_with_a_full_message(tmp_path, monkeypatch):
    """A pin whose record cannot verify refuses the space at load."""
    monkeypatch.setenv("GB_HOME", str(tmp_path / "gbhome"))
    released = release_catalogue(tmp_path)
    bad = {**released.entry("acme"), "commit": "1" * 40}
    with override_catalogue_settings(
        _settings(tmp_path, released, catalogues_enabled=True)
    ):
        with pytest.raises(ValueError) as err:
            Space(f"file://{_space_dir(tmp_path, [bad])}")
    message = str(err.value)
    assert "'acme'" in message and released.version in message and "1" * 40 in message
    assert "names commit" in message
