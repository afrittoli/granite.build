#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Parsing a recipe's ``recipe.yaml``.

The ``steps:`` requirement parsing itself (well-formed references, valid
ranges, the errors for each malformed form) is covered by
``test_recipe_channels.py``; these tests cover the rest of the document:
the name, the description, unknown keys and reading the file.
"""

import pytest
import yaml

from gbserver.catalogue import CatalogueError, parse_recipe, read_recipe


def _recipe() -> dict:
    return {
        "name": "eval-smoke",
        "description": "Quick accuracy and latency check of one model.",
        "steps": {"acme:eval/score@2": ">=2.3,<3"},
    }


def test_valid_recipe():
    recipe = parse_recipe(_recipe(), "f00d")
    assert recipe.name == "eval-smoke"
    assert recipe.description.startswith("Quick")
    assert recipe.requirements == {"acme:eval/score@2": ">=2.3,<3"}
    assert recipe.sha256 == "f00d"
    assert recipe.source == "local"


def test_recipe_without_steps_has_no_requirements():
    assert parse_recipe({"name": "plain"}).requirements == {}
    assert parse_recipe({"name": "plain", "steps": None}).requirements == {}


def test_extra_keys_are_refused():
    raw = _recipe()
    raw["pins"] = []
    with pytest.raises(CatalogueError, match=r"unknown keys \['pins'\]"):
        parse_recipe(raw)
    raw = _recipe()
    raw["catalogues"] = []
    with pytest.raises(CatalogueError, match=r"unknown keys \['catalogues'\]"):
        parse_recipe(raw)


def test_a_bad_description_is_refused():
    raw = _recipe()
    raw["description"] = 3
    with pytest.raises(CatalogueError, match="description must be text"):
        parse_recipe(raw)


@pytest.mark.parametrize("raw", [[], "x", {"name": "Bad Name"}, {"name": None}])
def test_malformed_document(raw):
    with pytest.raises(CatalogueError):
        parse_recipe(raw)


def test_read_recipe(tmp_path):
    assert read_recipe(tmp_path) is None
    (tmp_path / "recipe.yaml").write_text(yaml.safe_dump(_recipe()))
    recipe = read_recipe(tmp_path)
    assert recipe.name == "eval-smoke"
    assert recipe.sha256  # the digest of the file's bytes
    (tmp_path / "recipe.yaml").write_text("name: [unclosed\n")
    with pytest.raises(CatalogueError, match="cannot read recipe.yaml"):
        read_recipe(tmp_path)
