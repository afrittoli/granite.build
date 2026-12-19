#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""LAZY loading: release records are read eagerly, trees only when used."""

import shutil

import pytest
from libgbtest.catalogue import (
    new_keypair,
    publish_release_pypi,
    pypi_entry,
    release_catalogue,
)
from libgbtest.pypi import PyPIServer

from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
)
from gbserver.catalogue import store as store_module
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings


def _settings(tmp_path, released, **overrides) -> GBServerDeploymentSettings:
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost", "127.0.0.1"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(
                name="acme-ci", public_key_file=str(released.public_key)
            )
        ],
        catalogue_record_sources=[released.record_sources()],
    )
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _entry(released, **overrides) -> CatalogueEntry:
    return CatalogueEntry(**{**released.entry("acme"), **overrides})


def _pool(tmp_path, released, entries=None, **settings) -> CataloguePool:
    return CataloguePool(
        entries or [_entry(released)],
        CatalogueResolver(_settings(tmp_path, released, **settings)),
    )


class _GitCalls:
    """Count the record fetches and tree fetches made through the store."""

    def __init__(self, monkeypatch):
        self.records = 0
        self.trees = 0
        real = store_module._run_git

        def counting(args, cwd, env):
            if args[0] == "fetch":
                # ``fetch ... <url> HEAD`` reads a records repo; any other
                # ref is a pinned tree.
                if args[-1] == "HEAD":
                    self.records += 1
                else:
                    self.trees += 1
            return real(args, cwd, env)

        monkeypatch.setattr(store_module, "_run_git", counting)


def test_load_records_fetches_records_not_trees(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    calls = _GitCalls(monkeypatch)
    pool = _pool(tmp_path, released)

    pool.load_records()

    assert calls.records >= 1
    assert calls.trees == 0
    assert pool._records  # the record phase's result is kept in memory
    assert not pool.resolver.store().has_tree(released.uri, released.commit)


def test_second_load_makes_no_git_call(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    _pool(tmp_path, released).load_records()

    calls = _GitCalls(monkeypatch)
    _pool(tmp_path, released).load_records()

    assert (calls.records, calls.trees) == (0, 0)


def test_bad_signature_fails_load(tmp_path):
    released = release_catalogue(tmp_path, sign=False)
    with pytest.raises(CatalogueError, match="no trusted signer"):
        _pool(tmp_path, released).load_records()


def test_wrong_commit_fails_load(tmp_path):
    released = release_catalogue(tmp_path)
    with pytest.raises(CatalogueError, match="names commit"):
        _pool(
            tmp_path, released, [_entry(released, commit="0" * 40)]
        ).load_records()


def test_missing_approval_fails_load(tmp_path):
    released = release_catalogue(tmp_path)
    security = new_keypair(tmp_path, "security")
    with pytest.raises(CatalogueError, match="not approved"):
        _pool(
            tmp_path,
            released,
            catalogue_require_approval=True,
            catalogue_approvers=[
                CatalogueSignerConfig(
                    name="org-security", public_key_file=str(security[1])
                )
            ],
        ).load_records()


def test_deleted_tree_repo_fails_only_builds_that_use_it(tmp_path):
    released = release_catalogue(tmp_path)
    pool = _pool(tmp_path, released)
    pool.load_records()  # the record is cached; its tree was not fetched

    shutil.rmtree(released.bare)

    with pytest.raises(CatalogueError, match="cannot fetch"):
        pool.lookup("eval/toy-accuracy")

    fresh = _pool(tmp_path, released)
    fresh.load_records()  # the cached record still loads
    with pytest.raises(CatalogueError, match="cannot fetch"):
        fresh.validate()


def test_verify_tree_runs_at_most_once_per_tree(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    assert _pool(tmp_path, released).lookup("eval/toy-accuracy") is not None

    calls = []
    monkeypatch.setattr(
        "gbserver.catalogue.resolver.verify_tree",
        lambda *args, **kwargs: calls.append(1),
    )

    assert _pool(tmp_path, released).lookup("eval/toy-accuracy") is not None
    assert calls == []


def test_unverified_pypi_is_not_installed_under_fail(tmp_path):
    released = release_catalogue(tmp_path, key_stem="acme-ci")
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    _wheel, digest = publish_release_pypi(released, wheels)
    mallory = new_keypair(tmp_path, "mallory")
    signers = [
        CatalogueSignerConfig(name="mallory", public_key_file=str(mallory[1]))
    ]
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(
            **pypi_entry(released, "acme", index.simple_url, digest)
        )
        pool = CataloguePool(
            [entry],
            CatalogueResolver(
                _settings(
                    tmp_path,
                    released,
                    catalogue_trusted_signers=signers,
                    catalogue_record_sources=[],
                )
            ),
        )
        with pytest.raises(CatalogueError, match="no trusted signer"):
            pool.load_records()

    assert not list((tmp_path / "store").glob("shared/*/sha256-*"))
