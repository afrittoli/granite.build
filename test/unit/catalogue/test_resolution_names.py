#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for the record identity check against the names an entry claims.

The record cache is keyed by uri, version and commit: a second entry that
reuses a cached record must not be able to claim a different catalogue name
or source than the one the record was verified to name.
"""

from pathlib import Path

import pytest
from libgbtest.catalogue import release_catalogue

from gbserver.catalogue import CatalogueEntry, CatalogueError, CatalogueResolver
from gbserver.types.deployment import (
    CatalogueSignerConfig,
    GBServerDeploymentSettings,
)


def _settings(tmp_path: Path, released) -> GBServerDeploymentSettings:
    return GBServerDeploymentSettings(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(name="ci", public_key_file=str(released.public_key))
        ],
        catalogue_record_sources=[released.record_sources()],
    )


def _entry(released, **overrides) -> CatalogueEntry:
    values = dict(uri=released.uri, version=released.version, commit=released.commit)
    values.update(overrides)
    return CatalogueEntry(**values)


def test_cached_record_is_rechecked_against_the_entry(tmp_path):
    released = release_catalogue(tmp_path)
    resolver = CatalogueResolver(_settings(tmp_path, released))
    # Opens and verifies the release, filling the record cache.
    rec = resolver.open_record(_entry(released, catalogue="acme-eval"))
    assert rec.record.catalogue == "acme-eval" and rec.signer == "ci"
    # The same uri/version/commit reuses the cached record: a lying entry
    # must still be refused.
    with pytest.raises(CatalogueError):
        resolver.open_record(_entry(released, catalogue="core"))
    with pytest.raises(CatalogueError):
        resolver.open_record(
            _entry(released, catalogue="acme-eval", source="https://evil.example/x/y")
        )


def test_record_identity_is_checked_on_a_cold_open_too(tmp_path):
    released = release_catalogue(tmp_path)
    resolver = CatalogueResolver(_settings(tmp_path, released))
    with pytest.raises(CatalogueError):
        resolver.open_record(_entry(released, catalogue="core"))
