#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Local recipes can be turned off on a server (RCP-L).

A ``recipe.yaml`` submitted with the build archive is unpinned content, so
two different local recipes of one name look the same in lineage; lineage
now carries the sha256 of the recipe's bytes, and the
``catalogue_local_recipes`` setting lets a server refuse a local recipe
while a recipe pinned from a repository and a build without a recipe stay
allowed.
"""

from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from gbcommon.uri.space import SpaceURI
from gbserver.build.build import Build
from gbserver.build.space import Space
from gbserver.catalogue import (
    override_catalogue_settings,
    parse_recipe,
)
from gbserver.catalogue.recipe import local_recipe_refusal
from gbserver.types.deployment import GBServerDeploymentSettings

pytestmark = pytest.mark.standalone

TOY_ACCURACY = "eval/toy-accuracy"
_REPO = Path(__file__).resolve().parents[3]
_DEMO_STEPS = _REPO / "demo" / "catalogue" / "repos" / "acme-eval-steps"

REFUSAL = (
    "recipe eval-smoke: local recipes are turned off on this server "
    "(catalogue_local_recipes: refuse); use a recipe pinned from a repository"
)


@pytest.fixture(autouse=True)
def _reset_space_uri():
    yield
    SpaceURI.set_baseuris(["file:"], {})


def _recipe_doc() -> dict:
    """A recipe pinning the demo toy step from the space's file:// catalogue."""
    return {
        "name": "eval-smoke",
        "description": "Toy accuracy run.",
        "catalogues": [
            {
                "name": "acme-eval",
                "uri": _DEMO_STEPS.resolve().as_uri(),
                "steps": [f"{TOY_ACCURACY}@1"],
            }
        ],
    }


# -- local_recipe_refusal: the refusal helper --------------------------------


def test_refuse_rejects_a_local_recipe():
    """Under refuse, a local recipe gets the pin-it-from-a-repository error."""
    recipe = parse_recipe(_recipe_doc(), development_server=True)
    settings = GBServerDeploymentSettings(catalogue_local_recipes="refuse")
    with override_catalogue_settings(settings):
        assert local_recipe_refusal(recipe) == REFUSAL


def test_refuse_allows_a_recipe_pinned_from_a_repository():
    """Under refuse, a recipe pinned from a repository is not refused."""
    recipe = replace(
        parse_recipe(_recipe_doc(), development_server=True), source="pinned"
    )
    settings = GBServerDeploymentSettings(catalogue_local_recipes="refuse")
    with override_catalogue_settings(settings):
        assert local_recipe_refusal(recipe) is None


def test_allow_keeps_local_recipes():
    """The default setting keeps the local-recipe path."""
    recipe = parse_recipe(_recipe_doc(), development_server=True)
    with override_catalogue_settings(GBServerDeploymentSettings()):
        assert local_recipe_refusal(recipe) is None


# -- catalogue_local_recipes: build validation --------------------------------


def _space_dir(tmp_path: Path) -> Path:
    """A space whose one catalogue is the demo steps repo, over file://."""
    space_dir = tmp_path / "space"
    space_dir.mkdir()
    space = {
        "name": "local-recipes-test",
        "secret_manager": {"type": "local", "config": {}},
        "base_uris": [(tmp_path / "base").resolve().as_uri()],
        "catalogues": [{"name": "acme-eval", "uri": _DEMO_STEPS.resolve().as_uri()}],
    }
    (tmp_path / "base").mkdir(exist_ok=True)
    (space_dir / "space.yaml").write_text(yaml.safe_dump(space))
    return space_dir


def _build_dir(tmp_path: Path, recipe: bool) -> Path:
    """A one-target build using the toy step, with or without a recipe.yaml."""
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "environment.yaml").write_text("name: e\ntype: Bash\nconfig: {}\n")
    (build_dir / "build.yaml").write_text(
        yaml.safe_dump(
            {
                "granite.build": {
                    "name": "local-recipes-build",
                    "targets": {
                        "t": {
                            "environment_uri": "file:.",
                            "steps": [
                                {
                                    "step_uri": (
                                        f"space://steps/acme-eval:{TOY_ACCURACY}@1"
                                    )
                                }
                            ],
                        }
                    },
                }
            }
        )
    )
    if recipe:
        (build_dir / "recipe.yaml").write_text(yaml.safe_dump(_recipe_doc()))
    return build_dir


def _validate(tmp_path: Path, build_dir: Path, space_dir: Path, **settings):
    """Create and validate a build against ``space_dir``; return its errors."""
    values = dict(
        catalogue_local_recipes="refuse",
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    values.update(settings)
    with override_catalogue_settings(GBServerDeploymentSettings(**values)):
        try:
            build = Build(
                build_dir=build_dir,
                space=Space(space_dir.resolve().as_uri()),
                workspace_dir=tmp_path / "ws",
            )
        except ValueError as exc:
            # A refusal can surface while the build is created.
            return [str(exc.__cause__ or exc)]
        errors = build.validate()
    return [str(error.error) for error in errors.errors]


def test_validation_refuses_a_local_recipe(tmp_path, monkeypatch):
    """Under refuse, a build carrying a recipe.yaml is refused when validated."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    space_dir = _space_dir(tmp_path)
    build_dir = _build_dir(tmp_path, recipe=True)

    errors = _validate(tmp_path, build_dir, space_dir)

    assert any(REFUSAL in error for error in errors)


def test_validation_allows_a_build_without_a_recipe_under_refuse(
    tmp_path, monkeypatch
):
    """Under refuse, a build without a recipe is not refused."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    space_dir = _space_dir(tmp_path)
    build_dir = _build_dir(tmp_path, recipe=False)

    errors = _validate(tmp_path, build_dir, space_dir)

    assert not any("local recipes" in error for error in errors)


def test_validation_keeps_a_local_recipe_under_allow(tmp_path, monkeypatch):
    """The default setting keeps the local-recipe path."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    space_dir = _space_dir(tmp_path)
    build_dir = _build_dir(tmp_path, recipe=True)

    errors = _validate(
        tmp_path, build_dir, space_dir, catalogue_local_recipes="allow"
    )

    assert not any("local recipes" in error for error in errors)


def test_validation_refuses_a_local_recipe_with_no_pins(tmp_path, monkeypatch):
    """Under refuse, a recipe.yaml with no pins is refused too."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    space_dir = _space_dir(tmp_path)
    build_dir = _build_dir(tmp_path, recipe=False)
    doc = _recipe_doc()
    doc.pop("pins", None)
    (build_dir / "recipe.yaml").write_text(yaml.safe_dump(doc))

    errors = _validate(tmp_path, build_dir, space_dir)

    assert any(REFUSAL in error for error in errors)
