#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A recipe's pins resolve its steps from the releases it names.

acme-eval 1.0.0 and 1.1.0 are released into one ``git+file`` bare repo; the
space pins 1.1.0.  Nothing leaves the machine.
"""

import hashlib
import logging
import shutil
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml
from libgbtest.catalogue import (
    approve_release,
    git_approval_source,
    new_keypair,
    release_catalogue_versions,
)

from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.catalogue import (
    RECIPE_FILE,
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
    install_recipe,
    override_catalogue_settings,
    parse_recipe,
)
from gbserver.catalogue import store as store_module
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings

pytestmark = pytest.mark.standalone

TOY_ACCURACY = "eval/toy-accuracy"
TOY_LATENCY = "eval/toy-latency"
SCORE = "eval/toy-accuracy/bash/bash_scripts/toy-accuracy/score.py"


@pytest.fixture(autouse=True)
def _reset_space_uri():
    yield
    SpaceURI.set_baseuris(["file:"], {})


@pytest.fixture(name="releases")
def _releases(tmp_path):
    return release_catalogue_versions(tmp_path, ["1.0.0", "1.1.0"], key_stem="acme-ci")


def _settings(tmp_path: Path, released, **overrides) -> GBServerDeploymentSettings:
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(
                name="acme-ci", public_key_file=str(released.public_key)
            )
        ],
        catalogue_record_sources=[released.record_sources()],
    )
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _recipe(released, steps, name: str = "acme-eval", uri: str = "") -> dict:
    return {
        "name": "eval-smoke",
        "catalogues": [
            {
                "name": name,
                "uri": uri or released.uri,
                "version": released.version,
                "commit": released.commit,
                "steps": [f"{s}@1" if "@" not in s else s for s in steps],
            }
        ],
    }


def _space_pool(tmp_path, releases, settings=None) -> CataloguePool:
    space = releases["1.1.0"]
    return CataloguePool(
        [CatalogueEntry(**space.entry("acme"))],
        CatalogueResolver(
            settings or _settings(tmp_path, space), space_name="cat-space"
        ),
    )


def _recipe_pool(tmp_path, releases, steps=(TOY_ACCURACY,), **kwargs):
    recipe = parse_recipe(_recipe(releases["1.0.0"], steps))
    return _space_pool(tmp_path, releases, **kwargs).with_recipe(recipe)


def test_recipe_pin_serves_its_release_and_other_steps_come_from_the_space(
    tmp_path, releases, caplog
):
    pool = _recipe_pool(tmp_path, releases)
    with caplog.at_level(logging.WARNING, logger="gbserver.catalogue.pool"):
        accuracy = pool.lookup(TOY_ACCURACY)
        pool.lookup(TOY_ACCURACY)
    latency = pool.lookup(TOY_LATENCY)
    assert accuracy.catalogue.entry.version == "1.0.0"
    assert accuracy.catalogue.entry.commit == releases["1.0.0"].commit
    assert "# release 1.0.0" in (accuracy.catalogue.root / SCORE).read_text()
    assert "# release 1.1.0" not in (accuracy.catalogue.root / SCORE).read_text()
    assert latency.catalogue.entry.version == "1.1.0"
    assert "# release 1.1.0" in (latency.catalogue.root / SCORE).read_text()
    warnings = [r.getMessage() for r in caplog.records]
    assert warnings == [
        "recipe eval-smoke pins acme-eval 1.0.0, the space pins 1.1.0; "
        "eval/toy-accuracy@1 comes from 1.0.0"
    ]


def test_lineage_of_recipe_and_space_pins(tmp_path, releases):
    pool = _recipe_pool(tmp_path, releases)
    accuracy = pool.lookup(TOY_ACCURACY).lineage()
    latency = pool.lookup(TOY_LATENCY).lineage()
    assert accuracy["pinned_by"] == "recipe"
    assert accuracy["catalogue"] == "acme"  # the space's name for the uri
    assert accuracy["version"] == "1.0.0"
    assert accuracy["commit"] == releases["1.0.0"].commit
    assert accuracy["signer"] == "acme-ci" and accuracy["verification"] == "verified"
    assert accuracy["recipe"] == {
        "name": "eval-smoke",
        "source": "local",
        "uri": "",
        "commit": "",
        "path": "",
        # no file backs this recipe (parse_recipe, not read_recipe)
        "sha256": "",
    }
    assert accuracy["space_version"] == "1.1.0"
    assert accuracy["space_commit"] == releases["1.1.0"].commit
    assert latency["pinned_by"] == "space"
    assert "recipe" not in latency and "space_version" not in latency


def test_lineage_of_a_pinned_recipe_keeps_uri_commit_path_and_adds_sha256(
    tmp_path, releases
):
    """A recipe pinned from a repository records its file's sha256 too.

    A pinned recipe (RCP-3's ``--recipe git+...@<commit>//<path>``) carries
    the digest of the ``recipe.yaml`` bytes the server read; its uri, commit
    and path stay as today (empty until RCP-3 lands).
    """
    digest = "b" * 64
    recipe = replace(
        parse_recipe(_recipe(releases["1.0.0"], [TOY_ACCURACY])),
        source="pinned",
        sha256=digest,
    )
    pool = _space_pool(tmp_path, releases).with_recipe(recipe)
    lineage = pool.lookup(TOY_ACCURACY).lineage()
    assert lineage["recipe"] == {
        "name": "eval-smoke",
        "source": "pinned",
        "uri": "",
        "commit": "",
        "path": "",
        "sha256": digest,
    }


def test_lineage_of_a_recipe_pin_when_the_space_follows_a_branch(tmp_path, releases):
    space = releases["1.1.0"]
    settings = _settings(tmp_path, space, development_server=True)
    pool = CataloguePool(
        [CatalogueEntry(name="acme", catalogue="acme-eval", uri=space.uri, branch="main")],
        CatalogueResolver(settings, space_name="cat-space"),
    ).with_recipe(parse_recipe(_recipe(releases["1.0.0"], [TOY_ACCURACY])))
    lineage = pool.lookup(TOY_ACCURACY).lineage()
    assert lineage["pinned_by"] == "recipe"
    assert lineage["version"] == "1.0.0"
    assert lineage["commit"] == releases["1.0.0"].commit
    assert lineage["space_branch"] == "main"
    assert "space_version" not in lineage
    assert "space_commit" not in lineage


def test_recipe_pinning_the_space_release_records_no_space_version(tmp_path, releases):
    recipe = parse_recipe(_recipe(releases["1.1.0"], [TOY_ACCURACY]))
    pool = _space_pool(tmp_path, releases).with_recipe(recipe)
    lineage = pool.lookup(TOY_ACCURACY).lineage()
    assert lineage["pinned_by"] == "recipe" and lineage["version"] == "1.1.0"
    assert "space_version" not in lineage and "space_commit" not in lineage


def test_recipe_pin_of_an_unlisted_uri_is_refused(tmp_path, releases):
    other = "git+file:///nowhere/other.git"
    recipe = parse_recipe(_recipe(releases["1.0.0"], [TOY_ACCURACY], uri=other))
    with pytest.raises(CatalogueError) as err:
        _space_pool(tmp_path, releases).with_recipe(recipe)
    assert f"recipe eval-smoke pins {other}, which space cat-space does not list" in (
        str(err.value)
    )
    assert not (tmp_path / "store").exists()


def test_mallory_signed_release_is_refused_with_the_space_pin_message(tmp_path):
    mallory = new_keypair(tmp_path, "mallory")
    releases = release_catalogue_versions(
        tmp_path, ["1.0.0", "1.1.0"], key_stem="acme-ci", keys={"1.0.0": mallory}
    )
    pool = _recipe_pool(tmp_path, releases)
    with pytest.raises(CatalogueError) as err:
        pool.lookup(TOY_ACCURACY)
    # The same release pinned by the space fails with the same reason.
    direct_settings = _settings(tmp_path / "direct", releases["1.1.0"])
    with pytest.raises(CatalogueError) as direct:
        CatalogueResolver(direct_settings).open(
            CatalogueEntry(**releases["1.0.0"].entry("acme"))
        )
    assert err.value.reason == direct.value.reason
    assert err.value.version == "1.0.0"
    assert err.value.commit == releases["1.0.0"].commit
    # the space's own release still serves the steps the recipe does not pin
    assert pool.lookup(TOY_LATENCY).catalogue.entry.version == "1.1.0"


def test_requested_major_other_than_the_pinned_one_is_refused(tmp_path, releases):
    pool = _recipe_pool(tmp_path, releases)
    with pytest.raises(CatalogueError) as err:
        pool.lookup(TOY_ACCURACY, 2)
    assert "build asks eval/toy-accuracy@2; recipe eval-smoke pins @1" in str(err.value)
    assert pool.lookup(TOY_ACCURACY, 1).catalogue.entry.version == "1.0.0"
    assert pool.lookup(TOY_ACCURACY).step.major == 1


def test_step_missing_from_the_pinned_release_is_an_error(tmp_path):
    def drop_latency(tree: Path, version: str) -> None:
        if version == "1.0.0":
            shutil.rmtree(tree / TOY_LATENCY)
        elif not (tree / TOY_LATENCY).exists():
            shutil.copytree(
                Path(__file__).resolve().parents[3]
                / "demo/catalogue/repos/acme-eval-steps"
                / TOY_LATENCY,
                tree / TOY_LATENCY,
            )

    releases = release_catalogue_versions(
        tmp_path, ["1.0.0", "1.1.0"], key_stem="acme-ci", edit=drop_latency
    )
    pool = _recipe_pool(tmp_path, releases, steps=(TOY_LATENCY,))
    with pytest.raises(CatalogueError) as err:
        pool.lookup(TOY_LATENCY)
    assert (
        "recipe eval-smoke pins eval/toy-latency@1 to acme-eval 1.0.0, which "
        "does not have it" in str(err.value)
    )
    with pytest.raises(CatalogueError, match="does not have it"):
        pool.validate_recipe()


def test_disallowed_host_never_runs_git(tmp_path, releases, monkeypatch):
    def no_git(*_args, **_kwargs):
        raise AssertionError("git was run for a disallowed host")

    monkeypatch.setattr(store_module, "_run_git", no_git)
    settings = _settings(tmp_path, releases["1.1.0"], catalogue_allowed_hosts=[])
    pool = _recipe_pool(tmp_path, releases, settings=settings)
    with pytest.raises(CatalogueError, match="not in catalogue_allowed_hosts") as err:
        pool.lookup(TOY_ACCURACY)
    assert err.value.version == "1.0.0"


def test_validate_opens_recipe_pins_and_warns_of_unused_steps(tmp_path, releases):
    pool = _recipe_pool(tmp_path, releases, steps=(TOY_ACCURACY, TOY_LATENCY))
    pool.lookup(TOY_ACCURACY)
    assert pool.validate_recipe() == [
        "recipe eval-smoke pins eval/toy-latency@1, which the build does not use"
    ]
    pool.lookup(TOY_LATENCY)
    assert pool.validate_recipe() == []
    pool.validate()


def test_recipe_pin_needs_an_approval_when_the_server_requires_them(tmp_path, releases):
    security = new_keypair(tmp_path, "security")
    approvals = tmp_path / "approvals.git"
    approve_release(releases["1.0.0"], security, approvals, path="approvals")
    settings = _settings(
        tmp_path,
        releases["1.1.0"],
        catalogue_record_sources=[
            git_approval_source(releases["1.1.0"], approvals, path="approvals")
        ],
        catalogue_require_approval=True,
        catalogue_approvers=[
            CatalogueSignerConfig(name="org-security", public_key_file=str(security[1]))
        ],
    )
    # 1.0.0 is approved: the recipe pin serves it.
    hit = _recipe_pool(tmp_path, releases, settings=settings).lookup(TOY_ACCURACY)
    lineage = hit.lineage()
    assert lineage["approval"] == "approved"
    assert lineage["approver"] == "org-security"
    # 1.1.0 is not approved: a recipe pinning it is refused like the space pin.
    recipe = parse_recipe(_recipe(releases["1.1.0"], [TOY_ACCURACY]))
    pool = CataloguePool(
        [CatalogueEntry(**releases["1.0.0"].entry("acme"))],
        CatalogueResolver(settings, space_name="cat-space"),
    ).with_recipe(recipe)
    with pytest.raises(CatalogueError, match="requires an approval") as err:
        pool.lookup(TOY_ACCURACY)
    assert err.value.version == "1.1.0"


def test_recipe_overlay_survives_overrides_and_recorded_commits(tmp_path, releases):
    pool = _recipe_pool(tmp_path, releases)
    assert pool.with_overrides({}).recipe is pool.recipe
    assert pool.without_overrides().recipe is pool.recipe
    assert pool.with_recorded_commits({}).recipe is pool.recipe
    assert pool.without_recipe().recipe is None
    assert pool.without_recipe().lookup(TOY_ACCURACY).catalogue.entry.version == (
        "1.1.0"
    )


# -- install_recipe: the build directory's recipe.yaml ------------------------


def _build_dir(tmp_path: Path, recipe: dict) -> Path:
    build_dir = tmp_path / "build"
    build_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / RECIPE_FILE).write_text(yaml.safe_dump(recipe))
    return build_dir


def _resolve(uri: str) -> Path:
    with SpaceURI.with_current_env_class_name("Bash"):
        return Path(urlparse(URI.get_uri(uri).uri.geturl()).path)


def test_installed_recipe_resolves_space_uris_and_a_later_build_has_none(
    tmp_path, releases
):
    settings = _settings(tmp_path, releases["1.1.0"])
    SpaceURI.set_baseuris(["file:"], {})
    SpaceURI.set_catalogues(_space_pool(tmp_path, releases, settings))
    build_dir = _build_dir(tmp_path, _recipe(releases["1.0.0"], [TOY_ACCURACY]))
    with override_catalogue_settings(settings):
        assert install_recipe(build_dir).name == "eval-smoke"
        path = _resolve(f"space://steps/{TOY_ACCURACY}")
        assert (
            "# release 1.0.0"
            in (path / "bash_scripts/toy-accuracy/score.py").read_text()
        )
        lineage = SpaceURI.catalogue_lineage(f"space://steps/{TOY_ACCURACY}")
        assert lineage["pinned_by"] == "recipe"
        # a later build without a recipe on the same thread gets no overlay:
        # the space's pin needs a qualified reference
        assert install_recipe(tmp_path / "no-recipe") is None
        assert SpaceURI.current_catalogues().recipe is None
        path = _resolve(f"space://steps/acme-eval:{TOY_ACCURACY}")
        assert (
            "# release 1.1.0"
            in (path / "bash_scripts/toy-accuracy/score.py").read_text()
        )
        lineage = SpaceURI.catalogue_lineage(f"space://steps/acme-eval:{TOY_ACCURACY}")
        assert lineage["pinned_by"] == "space"


def test_lineage_records_the_sha256_of_a_local_recipes_file(tmp_path, releases):
    """A local recipe's lineage carries the sha256 of its recipe.yaml bytes."""
    settings = _settings(tmp_path, releases["1.1.0"])
    SpaceURI.set_baseuris(["file:"], {})
    SpaceURI.set_catalogues(_space_pool(tmp_path, releases, settings))
    build_dir = _build_dir(tmp_path, _recipe(releases["1.0.0"], [TOY_ACCURACY]))
    digest = hashlib.sha256((build_dir / RECIPE_FILE).read_bytes()).hexdigest()
    with override_catalogue_settings(settings):
        install_recipe(build_dir)
        _resolve(f"space://steps/{TOY_ACCURACY}")
        lineage = SpaceURI.catalogue_lineage(f"space://steps/{TOY_ACCURACY}")
    assert lineage["pinned_by"] == "recipe"
    assert lineage["recipe"]["source"] == "local"
    assert lineage["recipe"]["sha256"] == digest


def test_two_local_recipes_of_one_name_differ_by_sha256(tmp_path, releases):
    """Two local recipes with the same name differ in lineage by their sha256."""
    settings = _settings(tmp_path, releases["1.1.0"])
    SpaceURI.set_baseuris(["file:"], {})
    SpaceURI.set_catalogues(_space_pool(tmp_path, releases, settings))
    digests = []
    for recipe in (
        _recipe(releases["1.0.0"], [TOY_ACCURACY]),
        _recipe(releases["1.1.0"], [TOY_ACCURACY]),
    ):
        build_dir = _build_dir(tmp_path / f"build-{len(digests)}", recipe)
        digests.append(
            hashlib.sha256((build_dir / RECIPE_FILE).read_bytes()).hexdigest()
        )
        with override_catalogue_settings(settings):
            install_recipe(build_dir)
            _resolve(f"space://steps/{TOY_ACCURACY}")
            lineage = SpaceURI.catalogue_lineage(f"space://steps/{TOY_ACCURACY}")
        assert lineage["pinned_by"] == "recipe"
        assert lineage["recipe"]["name"] == "eval-smoke"
        assert lineage["recipe"]["sha256"] == digests[-1]
    assert digests[0] != digests[1]


def test_recipe_pins_are_refused_when_catalogues_are_disabled(tmp_path, releases):
    SpaceURI.set_baseuris(["file:"], {})  # the space's catalogues were ignored
    build_dir = _build_dir(tmp_path, _recipe(releases["1.0.0"], [TOY_ACCURACY]))
    settings = _settings(tmp_path, releases["1.1.0"], catalogues_enabled=False)
    with override_catalogue_settings(settings):
        with pytest.raises(CatalogueError, match="catalogues_enabled off"):
            install_recipe(build_dir)
    assert not (tmp_path / "store").exists()


def test_recipe_pins_are_refused_when_the_space_lists_no_catalogues(tmp_path, releases):
    SpaceURI.set_baseuris(["file:"], {})
    build_dir = _build_dir(tmp_path, _recipe(releases["1.0.0"], [TOY_ACCURACY]))
    with override_catalogue_settings(_settings(tmp_path, releases["1.1.0"])):
        with pytest.raises(CatalogueError, match="the space lists no catalogues"):
            install_recipe(build_dir)


def test_build_creation_fails_on_a_recipe_of_an_unlisted_uri(tmp_path, releases):
    from gbserver.build.build import Build

    settings = _settings(tmp_path, releases["1.1.0"])
    SpaceURI.set_baseuris(["file:"], {})
    SpaceURI.set_catalogues(_space_pool(tmp_path, releases, settings))
    recipe = _recipe(
        releases["1.0.0"], [TOY_ACCURACY], uri="git+file:///nowhere/other.git"
    )
    build_dir = _build_dir(tmp_path, recipe)
    (build_dir / "build.yaml").write_text("name: b\ntargets: {}\n")
    with override_catalogue_settings(settings):
        with pytest.raises(ValueError) as err:
            Build(build_dir=build_dir, workspace_dir=tmp_path / "ws")
    assert isinstance(err.value.__cause__, CatalogueError)
    assert "does not list" in str(err.value.__cause__)
