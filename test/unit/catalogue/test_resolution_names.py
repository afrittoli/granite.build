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

from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
)
from gbserver.types.deployment import (
    CatalogueSignerConfig,
    GBServerDeploymentSettings,
)


def _settings(tmp_path: Path, released, **extra) -> GBServerDeploymentSettings:
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(name="ci", public_key_file=str(released.public_key))
        ],
        catalogue_record_sources=[released.record_sources()],
    )
    values.update(extra)
    return GBServerDeploymentSettings(**values)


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


def test_local_name_must_be_the_records_catalogue(tmp_path):
    released = release_catalogue(tmp_path)
    resolver = CatalogueResolver(_settings(tmp_path, released))
    # A local name that differs from the record's catalogue name is refused
    # unless the entry aliases the record's catalogue explicitly.
    with pytest.raises(CatalogueError) as caught:
        resolver.open_record(_entry(released, name="core"))
    assert "record names catalogue acme-eval, not core" in str(caught.value)
    assert "to alias it, add catalogue: acme-eval" in str(caught.value)
    # The aliased form is accepted.
    rec = resolver.open_record(_entry(released, name="core", catalogue="acme-eval"))
    assert rec.record.catalogue == "acme-eval"


def _two_releases(tmp_path: Path):
    """Two releases of the same catalogue name, signed by one key."""
    first = release_catalogue(tmp_path / "a")
    second = release_catalogue(
        tmp_path / "b",
        version="1.0.1",
        key=(first.private_key, first.public_key),
    )
    return first, second


def test_load_records_refuses_two_keyless_entries_of_one_catalogue(tmp_path):
    first, second = _two_releases(tmp_path)
    settings = _settings(
        tmp_path,
        first,
        catalogue_record_sources=[first.record_sources(), second.record_sources()],
    )
    pool = CataloguePool(
        [_entry(first), _entry(second)], CatalogueResolver(settings)
    )
    with pytest.raises(CatalogueError) as caught:
        pool.load_records()
    assert "catalogue name 'acme-eval' is taken in this space" in str(caught.value)


def test_load_records_refuses_a_keyless_entry_taken_by_a_named_one(tmp_path):
    first, second = _two_releases(tmp_path)
    settings = _settings(
        tmp_path,
        first,
        catalogue_record_sources=[first.record_sources(), second.record_sources()],
    )
    pool = CataloguePool(
        [_entry(first, name="acme-eval"), _entry(second)],
        CatalogueResolver(settings),
    )
    with pytest.raises(CatalogueError) as caught:
        pool.load_records()
    assert "catalogue name 'acme-eval' is taken in this space" in str(caught.value)
