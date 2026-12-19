#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Catalogues pinned as ``pypi+http://`` wheels, from an index on 127.0.0.1."""

import shutil

import pytest
from libgbtest.catalogue import (
    approve_release,
    catalogue_name,
    git_approval_source,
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
from gbserver.catalogue.store import space_scope
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings


@pytest.fixture(name="released")
def _released(tmp_path):
    return release_catalogue(tmp_path, key_stem="acme-ci")


@pytest.fixture(name="wheels")
def _wheels(tmp_path):
    path = tmp_path / "wheels"
    path.mkdir()
    return path


def _settings(tmp_path, released, **overrides):
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["127.0.0.1", "localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(
                name="acme-ci", public_key_file=str(released.public_key)
            )
        ],
    )
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _lineage(opened):
    pool = CataloguePool([opened.entry], CatalogueResolver())
    pool._opened[opened.entry.name] = opened
    hit = pool.lookup("eval/toy-accuracy")
    assert hit is not None
    return hit.lineage()


def _recipe_pin(released, name, simple_url, digest) -> dict:
    """A recipe.yaml ``catalogues:`` pin: no space-entry identity fields."""
    return {
        key: value
        for key, value in pypi_entry(released, name, simple_url, digest).items()
        if key != "catalogue"
    }


def test_wheel_pin_verifies_and_is_served(tmp_path, released, wheels):
    _wheel, digest = publish_release_pypi(released, wheels)
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        opened = CatalogueResolver(_settings(tmp_path, released)).open(entry)
    assert opened.signer == "acme-ci" and opened.verification == "verified"
    assert not opened.errors
    assert opened.record_source == f"wheel {entry.uri}"
    assert opened.root == (
        tmp_path / "store" / "shared" / _uri_digest(entry.identity_uri)
    ) / digest.replace(":", "-")
    assert (opened.root / "catalogue.yaml").is_file()
    lineage = _lineage(opened)
    assert lineage["channel"] == "pypi"
    assert lineage["digest"] == digest
    assert lineage["commit"] == released.commit
    assert lineage["access"] == "public"


def _uri_digest(uri):
    import hashlib

    return hashlib.sha256(uri.encode()).hexdigest()


def test_second_resolution_makes_no_http_request(tmp_path, released, wheels):
    _wheel, digest = publish_release_pypi(released, wheels)
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        CatalogueResolver(_settings(tmp_path, released)).open(entry)
        seen = len(index.requests)
        assert seen > 0
        opened = CatalogueResolver(_settings(tmp_path, released)).open(entry)
        assert len(index.requests) == seen
    assert opened.signer == "acme-ci"


def test_wheel_hash_mismatch_is_refused(tmp_path, released, wheels):
    publish_release_pypi(released, wheels)
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(
            **pypi_entry(released, "acme", index.simple_url, "sha256:" + "0" * 64)
        )
        with pytest.raises(CatalogueError) as err:
            CatalogueResolver(_settings(tmp_path, released)).open(entry)
    assert "pinned sha256" in err.value.reason
    assert not (tmp_path / "store" / "shared").exists()


def test_version_mismatch_between_record_and_pin(tmp_path, wheels):
    other = release_catalogue(tmp_path, version="2.0.0", key_stem="acme-ci")
    wheel, digest = publish_release_pypi(other, wheels)
    # The 2.0.0 wheel served as 1.0.0.
    wheel.rename(wheel.with_name(wheel.name.replace("2.0.0", "1.0.0")))
    with PyPIServer(wheels) as index:
        values = pypi_entry(other, "acme", index.simple_url, digest)
        values["uri"] = values["uri"].replace("==2.0.0", "==1.0.0")
        values["version"] = "1.0.0"
        with pytest.raises(CatalogueError) as err:
            CatalogueResolver(_settings(tmp_path, other)).open(CatalogueEntry(**values))
    assert "release record is for version 2.0.0, not 1.0.0" in err.value.reason


def test_commit_mismatch_is_refused(tmp_path, released, wheels):
    _wheel, digest = publish_release_pypi(released, wheels)
    with PyPIServer(wheels) as index:
        values = pypi_entry(released, "acme", index.simple_url, digest)
        values["commit"] = "f" * 40
        with pytest.raises(CatalogueError) as err:
            CatalogueResolver(_settings(tmp_path, released)).open(
                CatalogueEntry(**values)
            )
    assert f"names commit {released.commit}, not {'f' * 40}" in err.value.reason
    # Under fail an unverified bundle is not installed.
    assert not list((tmp_path / "store").glob("shared/*/sha256-*"))


def test_tampered_tree_is_refused(tmp_path, released, wheels):
    tampered = tmp_path / "tampered"
    shutil.copytree(released.pristine, tampered)
    step_file = next(p for p in sorted(tampered.rglob("*.sh")))
    step_file.write_text(step_file.read_text() + "\necho tampered\n")
    _wheel, digest = publish_release_pypi(released, wheels, tree=tampered)
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        with pytest.raises(CatalogueError) as err:
            CatalogueResolver(_settings(tmp_path, released)).open(entry)
        # Policy off still checks the tree against the record.
        with pytest.raises(CatalogueError) as off:
            CatalogueResolver(
                _settings(tmp_path, released, catalogue_policy="off")
            ).open(entry)
    assert "content hash" in err.value.reason or "hash" in err.value.reason
    assert "hash" in off.value.reason


def test_package_must_hold_the_catalogue(tmp_path, released, wheels):
    wheel, digest = publish_release_pypi(released, wheels)
    wheel.rename(
        wheels / wheel.name.replace(wheel.name.split("-")[0], "gb_catalogue_other")
    )
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(
            **pypi_entry(
                released, "acme", index.simple_url, digest, package="gb-catalogue-other"
            )
        )
        with pytest.raises(CatalogueError) as err:
            CatalogueResolver(_settings(tmp_path, released)).open(entry)
    assert (
        f"package gb-catalogue-other does not hold catalogue {catalogue_name(released)}"
        in err.value.reason
    )


def test_disallowed_index_host_is_refused_without_http(tmp_path, released, wheels):
    _wheel, digest = publish_release_pypi(released, wheels)
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        with pytest.raises(CatalogueError) as err:
            CatalogueResolver(
                _settings(tmp_path, released, catalogue_allowed_hosts=["localhost"])
            ).open(entry)
        assert index.requests == []
    assert err.value.reason == "host '127.0.0.1' is not in catalogue_allowed_hosts"


def test_private_pin_uses_only_its_secret(tmp_path, released, wheels):
    _wheel, digest = publish_release_pypi(released, wheels)
    with PyPIServer(wheels, username="ci", password="s3cret") as index:
        values = pypi_entry(released, "acme", index.simple_url, digest)
        values["credential"] = "ACME_PYPI"
        entry = CatalogueEntry(**values)
        settings = _settings(tmp_path, released)
        with pytest.raises(CatalogueError) as err:
            CatalogueResolver(settings, secrets={}, space_name="team").open(entry)
        assert index.requests == []
        opened = CatalogueResolver(
            settings, secrets={"ACME_PYPI": "ci:s3cret"}, space_name="team"
        ).open(entry)
    assert err.value.reason == (
        "the space has no secret 'ACME_PYPI' for the catalogue's 'credential'"
    )
    assert opened.signer == "acme-ci"
    assert space_scope("team") in opened.root.parts
    lineage = _lineage(opened)
    assert lineage["access"] == "private"
    assert "s3cret" not in repr(lineage)


def test_public_pin_uses_the_server_credential(tmp_path, released, wheels, monkeypatch):
    _wheel, digest = publish_release_pypi(released, wheels)
    monkeypatch.setenv("GBSERVER_CATALOGUE_CREDENTIAL_127_0_0_1", "ci:s3cret")
    with PyPIServer(wheels, username="ci", password="s3cret") as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        # A space secret is never used for a public pin.
        opened = CatalogueResolver(
            _settings(tmp_path, released), secrets={"ACME_PYPI": "nope:nope"}
        ).open(entry)
    assert opened.signer == "acme-ci"


def test_public_pin_without_credential_is_anonymous(tmp_path, released, wheels):
    _wheel, digest = publish_release_pypi(released, wheels)
    with PyPIServer(wheels, username="ci", password="s3cret") as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        with pytest.raises(CatalogueError, match="HTTP 401"):
            CatalogueResolver(_settings(tmp_path, released)).open(entry)
        assert all(auth == "" for _path, auth in index.requests)


def test_untrusted_signer_fails_and_warn_serves(tmp_path, released, wheels):
    _wheel, digest = publish_release_pypi(released, wheels)
    mallory = new_keypair(tmp_path, "mallory")
    signers = [CatalogueSignerConfig(name="mallory", public_key_file=str(mallory[1]))]
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        with pytest.raises(CatalogueError, match="no trusted signer"):
            CatalogueResolver(
                _settings(tmp_path, released, catalogue_trusted_signers=signers)
            ).open(entry)
        opened = CatalogueResolver(
            _settings(
                tmp_path,
                released,
                catalogue_trusted_signers=signers,
                catalogue_policy="warn",
            )
        ).open(entry)
    assert opened.verification == "failed" and opened.signer == "unverified"
    assert opened.errors and opened.errors[0].startswith(f"wheel {entry.uri}: ")


def test_policy_off_serves_without_a_signature_check(tmp_path, released, wheels):
    _wheel, digest = publish_release_pypi(released, wheels)
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        opened = CatalogueResolver(
            _settings(
                tmp_path, released, catalogue_policy="off", catalogue_trusted_signers=[]
            )
        ).open(entry)
    assert opened.verification == "off" and opened.signer == "unverified"
    assert opened.record.commit == released.commit


def test_signer_limited_to_the_identity_uri(tmp_path, released, wheels):
    _wheel, digest = publish_release_pypi(released, wheels)
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        signer = lambda uris: [  # noqa: E731
            CatalogueSignerConfig(
                name="acme-ci",
                public_key_file=str(released.public_key),
                catalogues=uris,
            )
        ]
        opened = CatalogueResolver(
            _settings(
                tmp_path,
                released,
                catalogue_trusted_signers=signer([entry.identity_uri]),
            )
        ).open(entry)
        assert opened.signer == "acme-ci"
        with pytest.raises(CatalogueError, match="no trusted signers"):
            CatalogueResolver(
                _settings(
                    tmp_path,
                    released,
                    catalogue_store_dir=str(tmp_path / "store2"),
                    catalogue_trusted_signers=signer([entry.uri]),
                )
            ).open(entry)


def test_approval_from_a_git_source(tmp_path, released, wheels):
    security = new_keypair(tmp_path, "security")
    approvals = tmp_path / "approvals.git"
    approve_release(released, security, approvals)
    _wheel, digest = publish_release_pypi(released, wheels)
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        sources = git_approval_source(released, approvals)
        sources["uri"] = entry.identity_uri
        sources["sources"] = []
        opened = CatalogueResolver(
            _settings(
                tmp_path,
                released,
                catalogue_record_sources=[sources],
                catalogue_require_approval=True,
                catalogue_approvers=[
                    CatalogueSignerConfig(
                        name="org-security", public_key_file=str(security[1])
                    )
                ],
            )
        ).open(entry)
    assert opened.approval == "approved" and opened.approver == "org-security"


def test_recipe_pins_another_version_of_the_space_package(tmp_path, wheels):
    from gbserver.catalogue.recipe import parse_recipe

    first = release_catalogue(tmp_path, key_stem="acme-ci")
    second = release_catalogue(
        tmp_path, version="1.1.0", key=(first.private_key, first.public_key)
    )
    _w1, digest1 = publish_release_pypi(first, wheels)
    _w2, digest2 = publish_release_pypi(second, wheels)
    with PyPIServer(wheels) as index:
        space_entry = CatalogueEntry(
            **pypi_entry(second, "acme", index.simple_url, digest2)
        )
        recipe_pin = _recipe_pin(first, "acme", index.simple_url, digest1)
        recipe = parse_recipe(
            {
                "name": "eval-smoke",
                "catalogues": [{**recipe_pin, "steps": ["eval/toy-accuracy@1"]}],
            }
        )
        pool = CataloguePool(
            [space_entry], CatalogueResolver(_settings(tmp_path, first))
        ).with_recipe(recipe)
        hit = pool.lookup("eval/toy-accuracy")
    assert hit is not None
    lineage = hit.lineage()
    assert lineage["pinned_by"] == "recipe"
    assert lineage["version"] == "1.0.0" and lineage["digest"] == digest1
    assert lineage["uri"] == recipe_pin["uri"]


def test_recipe_pin_with_a_wrong_digest_is_not_served_from_the_pool(tmp_path, wheels):
    from gbserver.catalogue.recipe import parse_recipe

    first = release_catalogue(tmp_path, key_stem="acme-ci")
    second = release_catalogue(
        tmp_path, version="1.1.0", key=(first.private_key, first.public_key)
    )
    _w1, digest1 = publish_release_pypi(first, wheels)
    _w2, digest2 = publish_release_pypi(second, wheels)
    with PyPIServer(wheels) as index:
        space_entry = CatalogueEntry(
            **pypi_entry(second, "acme", index.simple_url, digest2)
        )
        good = _recipe_pin(first, "acme", index.simple_url, digest1)
        bad = {**good, "digest": "sha256:" + "0" * 64}

        def recipe(name, pin):
            return parse_recipe(
                {
                    "name": name,
                    "catalogues": [{**pin, "steps": ["eval/toy-accuracy@1"]}],
                }
            )

        base = CataloguePool(
            [space_entry], CatalogueResolver(_settings(tmp_path, first))
        )
        assert base.with_recipe(recipe("a", good)).lookup("eval/toy-accuracy")
        with pytest.raises(CatalogueError, match="pinned sha256"):
            base.with_recipe(recipe("b", bad)).lookup("eval/toy-accuracy")


def test_recipe_dot_segments_cannot_name_another_package(tmp_path, wheels):
    from gbserver.catalogue.recipe import parse_recipe

    acme = release_catalogue(tmp_path, key_stem="acme-ci")
    with PyPIServer(wheels) as index:
        pin = _recipe_pin(acme, "core", index.simple_url, "sha256:" + "1" * 64)
        base = index.simple_url.rstrip("/")
        pin["uri"] = (
            f"pypi+{base}/gb-catalogue-core==1.0.0/../gb-catalogue-acme-eval==1.0.0"
        )
        with pytest.raises(CatalogueError, match="'..' segments"):
            parse_recipe(
                {
                    "name": "r",
                    "catalogues": [{**pin, "steps": ["eval/toy-accuracy@1"]}],
                }
            )
