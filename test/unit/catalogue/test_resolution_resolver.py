#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for the catalogue store and resolvers in :mod:`gbserver.catalogue`."""

import shutil
from pathlib import Path

import pytest
from libgbtest.catalogue import ReleasedCatalogue, git, release_catalogue

from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
    CatalogueStore,
)
from gbserver.catalogue.store import catalogue_host, uri_digest
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings


def _settings(tmp_path: Path, released=None, **overrides) -> GBServerDeploymentSettings:
    signers = []
    if released is not None:
        signers = [
            CatalogueSignerConfig(name="acme-ci", public_key_file=str(released.public_key))
        ]
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=signers,
    )
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _entry(released: ReleasedCatalogue, **overrides) -> CatalogueEntry:
    return CatalogueEntry(**{**released.entry("acme"), **overrides})


def _open(tmp_path, released, entry=None, **settings):
    resolver = CatalogueResolver(_settings(tmp_path, released, **settings))
    return resolver.open(entry or _entry(released))


# -- git resolver ---------------------------------------------------------


def test_git_catalogue_is_fetched_verified_and_stored(tmp_path):
    released = release_catalogue(tmp_path)
    opened = _open(tmp_path, released)
    assert opened.signer == "acme-ci" and not opened.errors and not opened.unreleased
    assert opened.root == tmp_path / "store" / uri_digest(released.uri) / released.commit
    assert (opened.root / "catalogue.yaml").is_file()
    assert not (opened.root / ".git").exists()
    step = opened.find_step("eval/toy-accuracy", None)
    assert step is not None and step.major == 1
    assert step.content_hash.startswith("sha256:")


def test_second_resolution_uses_the_store_without_network(tmp_path):
    released = release_catalogue(tmp_path)
    _open(tmp_path, released)
    shutil.rmtree(released.bare)  # the remote is gone
    opened = _open(tmp_path, released)
    assert opened.signer == "acme-ci"


def test_fetch_is_by_commit_and_shallow(tmp_path):
    released = release_catalogue(tmp_path)
    # A commit after the release must not change what is served.
    work = next(tmp_path.glob("*-work"))
    (work / "extra.txt").write_text("later")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "later")
    git(work, "push", "-q", str(released.bare), "main")
    opened = _open(tmp_path, released)
    assert not (opened.root / "extra.txt").exists()


def test_unfetchable_commit_names_catalogue_version_commit(tmp_path):
    released = release_catalogue(tmp_path)
    entry = _entry(released, commit="0" * 40)
    with pytest.raises(CatalogueError) as err:
        _open(tmp_path, released, entry)
    message = str(err.value)
    assert "'acme'" in message and released.version in message and "0" * 40 in message
    assert "cannot fetch" in message


def test_unreachable_remote_fails(tmp_path):
    released = release_catalogue(tmp_path)
    shutil.rmtree(released.bare)
    with pytest.raises(CatalogueError, match="cannot fetch"):
        _open(tmp_path, released)


# -- host allowlist -------------------------------------------------------


def test_git_file_counts_as_localhost():
    assert catalogue_host("git+file:///x/y.git") == "localhost"
    assert catalogue_host("git+https://Git.Example.com/o/r") == "git.example.com"
    assert catalogue_host("git+ssh://git@host.example:2222/o/r.git") == "host.example"


def test_empty_allowlist_refuses_git_catalogues(tmp_path):
    released = release_catalogue(tmp_path)
    with pytest.raises(CatalogueError, match="catalogue_allowed_hosts"):
        _open(tmp_path, released, catalogue_allowed_hosts=[])
    assert not (tmp_path / "store").exists()  # refused before any fetch


def test_other_host_is_refused_before_any_fetch(tmp_path):
    entry = CatalogueEntry(
        name="evil",
        uri="git+https://evil.example.com/o/r",
        version="1.0.0",
        commit="a" * 40,
    )
    resolver = CatalogueResolver(_settings(tmp_path))
    with pytest.raises(CatalogueError) as err:
        resolver.open(entry)
    assert "evil.example.com" in str(err.value) and "1.0.0" in str(err.value)
    assert not (tmp_path / "store").exists()


def test_allowlist_is_case_insensitive(tmp_path):
    released = release_catalogue(tmp_path)
    assert _open(tmp_path, released, catalogue_allowed_hosts=["LocalHost"])


def test_unsupported_scheme(tmp_path):
    entry = CatalogueEntry(
        name="x", uri="https://example.com/r", version="1.0.0", commit="a" * 40
    )
    with pytest.raises(CatalogueError, match="unsupported"):
        CatalogueResolver(_settings(tmp_path)).open(entry)


# -- verification: policy fail -------------------------------------------


def test_untrusted_signer_fails(tmp_path):
    released = release_catalogue(tmp_path)
    other = release_catalogue(tmp_path, key_stem="other")
    with pytest.raises(CatalogueError, match="no trusted signer"):
        CatalogueResolver(_settings(tmp_path, other)).open(_entry(released))


def test_no_trusted_signers_configured_fails(tmp_path):
    released = release_catalogue(tmp_path)
    with pytest.raises(CatalogueError, match="no trusted signers"):
        CatalogueResolver(_settings(tmp_path)).open(_entry(released))


def test_unsigned_release_fails(tmp_path):
    released = release_catalogue(tmp_path, sign=False)
    with pytest.raises(CatalogueError, match="no trusted signer"):
        _open(tmp_path, released)


def test_tree_not_matching_record_fails(tmp_path):
    def tamper(work: Path) -> None:
        score = work / "eval/toy-accuracy/bash/bash_scripts/toy-accuracy/score.py"
        score.write_text(score.read_text() + "\n# tampered\n")

    released = release_catalogue(tmp_path, tamper=tamper)
    with pytest.raises(CatalogueError, match="content hash mismatch"):
        _open(tmp_path, released)


def test_pinned_version_must_match_record(tmp_path):
    released = release_catalogue(tmp_path)
    with pytest.raises(CatalogueError, match="not 1.0.1|version"):
        _open(tmp_path, released, _entry(released, version="1.0.1"))


def test_missing_record_fails(tmp_path):
    released = release_catalogue(tmp_path)
    with pytest.raises(CatalogueError, match="cannot fetch"):
        _open(tmp_path, released, _entry(released, version="9.9.9"))


def test_record_naming_another_commit_fails(tmp_path):
    released = release_catalogue(tmp_path)
    work = next(tmp_path.glob("*-work"))
    later = git(work, "rev-parse", "HEAD")  # the commit holding the record
    # Pinning the record commit: the tree is fetched but the record names another.
    with pytest.raises(CatalogueError, match="names commit"):
        _open(tmp_path, released, _entry(released, commit=later))


def test_failure_is_kept_and_refused_without_refetch(tmp_path):
    released = release_catalogue(tmp_path, sign=False)
    with pytest.raises(CatalogueError):
        _open(tmp_path, released)
    store = CatalogueStore(tmp_path / "store")
    result = store.read_result(released.uri, released.commit, released.version)
    assert result and result["errors"]
    shutil.rmtree(released.bare)
    with pytest.raises(CatalogueError, match="no trusted signer"):
        _open(tmp_path, released)  # served from the kept result, no network


def test_changing_trusted_signers_reverifies(tmp_path):
    released = release_catalogue(tmp_path)
    other = release_catalogue(tmp_path, key_stem="other")
    with pytest.raises(CatalogueError):
        CatalogueResolver(_settings(tmp_path, other)).open(_entry(released))
    assert _open(tmp_path, released).signer == "acme-ci"


def test_verification_is_done_once_per_commit(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    _open(tmp_path, released)
    calls = []
    monkeypatch.setattr(
        "gbserver.catalogue.resolver.verify_release",
        lambda *a, **k: calls.append(1),
    )
    _open(tmp_path, released)
    assert calls == []


# -- verification: policy warn -------------------------------------------


def test_warn_continues_and_records_the_failure(tmp_path):
    released = release_catalogue(tmp_path, sign=False)
    opened = _open(tmp_path, released, catalogue_policy="warn")
    assert opened.signer == "unverified"
    assert opened.errors and "no trusted signer" in opened.errors[0]
    hit = CataloguePool([_entry(released)], CatalogueResolver(
        _settings(tmp_path, released, catalogue_policy="warn"))
    ).lookup("eval/toy-accuracy")
    lineage = hit.lineage()
    assert lineage["signer"] == "unverified"
    assert lineage["verification_errors"]


def test_warn_serves_a_tampered_tree(tmp_path):
    def tamper(work: Path) -> None:
        (work / "eval/toy-accuracy/bash/step.yaml").write_text(
            (work / "eval/toy-accuracy/bash/step.yaml").read_text() + "\n# x\n"
        )

    released = release_catalogue(tmp_path, tamper=tamper)
    opened = _open(tmp_path, released, catalogue_policy="warn")
    assert any("content hash mismatch" in e for e in opened.errors)
    assert opened.find_step("eval/toy-accuracy", 1) is not None


def test_warn_with_a_good_release_records_nothing(tmp_path):
    released = release_catalogue(tmp_path)
    opened = _open(tmp_path, released, catalogue_policy="warn")
    assert opened.errors == () and opened.signer == "acme-ci"


# -- file resolver --------------------------------------------------------


def _file_entry(name="dev") -> tuple:
    from libgbtest.catalogue import DEMO_REPOS

    return DEMO_REPOS / "acme-eval-steps"


def test_file_catalogue_refused_unless_development_server(tmp_path):
    root = tmp_path / "cat"
    shutil.copytree(_file_entry(), root)
    entry = CatalogueEntry(name="dev", uri=f"file://{root}")
    with pytest.raises(CatalogueError, match="development server"):
        CatalogueResolver(_settings(tmp_path)).open(entry)


def test_file_catalogue_is_read_live_and_unreleased(tmp_path):
    root = tmp_path / "cat"
    shutil.copytree(_file_entry(), root)
    # version and commit in space.yaml are ignored
    entry = CatalogueEntry(
        name="dev", uri=f"file://{root}", version="7.7.7", commit="b" * 40
    )
    pool = CataloguePool(
        [entry], CatalogueResolver(_settings(tmp_path, development_server=True))
    )
    first = pool.lookup("eval/toy-accuracy")
    lineage = first.lineage()
    assert lineage["signer"] == "unreleased"
    assert lineage["version"] == "" and lineage["commit"] == ""
    assert first.catalogue.unreleased
    score = root / "eval/toy-accuracy/bash/bash_scripts/toy-accuracy/score.py"
    score.write_text(score.read_text() + "\n# edited live\n")
    second = pool.lookup("eval/toy-accuracy")
    assert second.step.content_hash != first.step.content_hash
    assert not (tmp_path / "store").exists()  # no cache, nothing stored


def test_file_catalogue_without_catalogue_yaml(tmp_path):
    entry = CatalogueEntry(name="dev", uri=f"file://{tmp_path}")
    with pytest.raises(CatalogueError, match="catalogue.yaml"):
        CatalogueResolver(_settings(tmp_path, development_server=True)).open(entry)


# -- settings ---------------------------------------------------------------


def test_default_settings():
    s = GBServerDeploymentSettings()
    assert s.catalogues_enabled is False
    assert s.catalogue_allowed_hosts == [] and s.catalogue_trusted_signers == []
    assert s.catalogue_policy == "fail" and s.development_server is False


def test_default_store_dir_is_under_the_data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("GBSERVER_DATA_DIR", str(tmp_path / "data"))
    store = CatalogueResolver(GBServerDeploymentSettings()).store()
    assert store.root == tmp_path / "data" / "catalogues"


def test_settings_from_env_and_yaml(tmp_path):
    from gbserver.types.deployment import load_deployment_settings

    key = tmp_path / "k.pub"
    key.write_text("x")
    cfg = tmp_path / "d.yaml"
    cfg.write_text(
        "catalogue_trusted_signers:\n"
        f"  - {{name: ci, public_key_file: {key}}}\n"
    )
    s = load_deployment_settings(
        environ={
            "GBSERVER_DEPLOYMENT_CONFIG": str(cfg),
            "GBSERVER_CATALOGUES_ENABLED": "true",
            "GBSERVER_CATALOGUE_ALLOWED_HOSTS": "git.a.com, git.b.com",
            "GBSERVER_CATALOGUE_POLICY": "warn",
            "GBSERVER_DEVELOPMENT_SERVER": "1",
        }
    )
    assert s.catalogues_enabled and s.development_server
    assert s.catalogue_allowed_hosts == ["git.a.com", "git.b.com"]
    assert s.catalogue_policy == "warn"
    assert s.catalogue_trusted_signers[0].name == "ci"
