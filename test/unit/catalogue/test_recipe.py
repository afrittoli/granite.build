#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Parsing a recipe's ``recipe.yaml``."""

import pytest
import yaml

from gbserver.catalogue import CatalogueError, parse_recipe, read_recipe

COMMIT = "a" * 40


def _recipe(**pin) -> dict:
    entry = {
        "name": "acme-eval",
        "uri": "git+https://git.example.com/acme/eval-steps.git",
        "version": "1.0.0",
        "commit": COMMIT,
        "steps": ["eval/toy-accuracy@1", "eval/toy-latency@1"],
    }
    entry.update(pin)
    return {
        "name": "eval-smoke",
        "description": "Quick accuracy and latency check of one model.",
        "catalogues": [entry],
    }


def test_valid_recipe():
    recipe = parse_recipe(_recipe())
    assert recipe.name == "eval-smoke"
    assert recipe.description.startswith("Quick")
    (pin,) = recipe.pins
    assert pin.entry.name == "acme-eval"
    assert pin.entry.version == "1.0.0" and pin.entry.commit == COMMIT
    assert recipe.steps() == {"eval/toy-accuracy": 1, "eval/toy-latency": 1}
    assert recipe.step_pin("eval/toy-latency") == (pin, 1)
    assert recipe.step_pin("eval/other") is None


def test_recipe_without_catalogues_has_no_pins():
    assert parse_recipe({"name": "plain"}).pins == ()


def test_null_commit_says_to_run_recipe_update():
    with pytest.raises(CatalogueError) as err:
        parse_recipe(_recipe(commit=None))
    assert (
        "recipe eval-smoke: catalogue acme-eval pins no commit; run gb recipe update"
        in str(err.value)
    )


def test_missing_version_is_an_error():
    raw = _recipe()
    del raw["catalogues"][0]["version"]
    with pytest.raises(CatalogueError, match="pins no version"):
        parse_recipe(raw)


@pytest.mark.parametrize("step", ["eval/toy-accuracy", "eval/toy-accuracy@x", 3])
def test_step_without_major_is_an_error(step):
    with pytest.raises(CatalogueError, match="must be name@major"):
        parse_recipe(_recipe(steps=[step]))


def test_empty_steps_is_an_error():
    with pytest.raises(CatalogueError, match="must list steps"):
        parse_recipe(_recipe(steps=[]))


def test_duplicate_step_is_an_error():
    raw = _recipe(steps=["eval/toy-accuracy@1"])
    raw["catalogues"].append(
        {
            **raw["catalogues"][0],
            "name": "other",
            "uri": "git+https://git.example.com/acme/other.git",
            "steps": ["eval/toy-accuracy@2"],
        }
    )
    with pytest.raises(CatalogueError, match="eval/toy-accuracy is pinned twice"):
        parse_recipe(raw)
    with pytest.raises(CatalogueError, match="pinned twice"):
        parse_recipe(_recipe(steps=["eval/toy-accuracy@1", "eval/toy-accuracy@1"]))


def test_duplicate_catalogue_name_is_an_error():
    raw = _recipe(steps=["eval/toy-accuracy@1"])
    raw["catalogues"].append({**raw["catalogues"][0], "steps": ["eval/x@1"]})
    with pytest.raises(CatalogueError, match="duplicate catalogue name"):
        parse_recipe(raw)


def test_credential_is_refused():
    with pytest.raises(CatalogueError, match="cannot name a credential"):
        parse_recipe(_recipe(credential="ACME_TOKEN"))


def test_branch_is_refused():
    with pytest.raises(CatalogueError, match="branch is not accepted"):
        parse_recipe(_recipe(branch="main"))


def test_extra_keys_are_refused():
    with pytest.raises(CatalogueError, match="unknown keys in catalogues entry"):
        parse_recipe(_recipe(release="1.0.0"))
    raw = _recipe()
    raw["pins"] = []
    with pytest.raises(CatalogueError, match=r"unknown keys \['pins'\]"):
        parse_recipe(raw)


def test_file_pin_only_on_a_development_server():
    raw = _recipe(uri="file:///work/acme-eval-steps", version=None, commit=None)
    with pytest.raises(CatalogueError, match="only by a development server"):
        parse_recipe(raw, development_server=False)
    (pin,) = parse_recipe(raw, development_server=True).pins
    assert pin.entry.is_file
    # the CLI, which knows no server, does not check
    assert parse_recipe(raw).pins


@pytest.mark.parametrize("raw", [[], "x", {"name": "Bad Name"}, {"name": None}])
def test_malformed_document(raw):
    with pytest.raises(CatalogueError):
        parse_recipe(raw)


def test_read_recipe(tmp_path):
    assert read_recipe(tmp_path) is None
    (tmp_path / "recipe.yaml").write_text(yaml.safe_dump(_recipe()))
    assert read_recipe(tmp_path).name == "eval-smoke"
    (tmp_path / "recipe.yaml").write_text("name: [unclosed\n")
    with pytest.raises(CatalogueError, match="cannot read recipe.yaml"):
        read_recipe(tmp_path)
