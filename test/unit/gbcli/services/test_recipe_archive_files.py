#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The recipe and its lock file travel with the build archive.

``gb build start`` and ``gb build validate`` copy the build directory's
``recipe.yaml`` and its ``<recipe-name>.lock.yaml`` into the build folder
that becomes the archive, the way ``build.yaml`` and ``parameters.yaml``
travel (see :func:`gbcli.services.service_build.copy_recipe_files`).
"""

from pathlib import Path

import pytest
import yaml

from gbcli.services.service_build import copy_recipe_files

pytestmark = pytest.mark.standalone


def _build_dir(tmp_path: Path, recipe: dict = None, lock: str = None) -> Path:
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("granite.build: {name: b, targets: {}}\n")
    if recipe is not None:
        (build_dir / "recipe.yaml").write_text(yaml.safe_dump(recipe))
    if lock is not None:
        (build_dir / "eval-smoke.lock.yaml").write_text(lock)
    return build_dir


def test_the_recipe_and_its_lock_file_are_copied(tmp_path) -> None:
    build_dir = _build_dir(
        tmp_path,
        recipe={"name": "eval-smoke", "steps": {"acme:eval/score@2": ">=2.4"}},
        lock="version: 1\nsteps: {}\n",
    )
    out = tmp_path / "out"
    out.mkdir()

    copy_recipe_files(str(build_dir / "build.yaml"), str(out))

    assert (out / "recipe.yaml").is_file()
    # The lock file is found by the recipe's name.
    assert (out / "eval-smoke.lock.yaml").read_text() == "version: 1\nsteps: {}\n"


def test_a_recipe_without_a_lock_file_copies_the_recipe_alone(tmp_path) -> None:
    build_dir = _build_dir(tmp_path, recipe={"name": "eval-smoke"})
    out = tmp_path / "out"
    out.mkdir()

    copy_recipe_files(str(build_dir / "build.yaml"), str(out))

    assert (out / "recipe.yaml").is_file()
    assert list(out.iterdir()) == [out / "recipe.yaml"]


def test_a_build_without_a_recipe_copies_nothing(tmp_path) -> None:
    build_dir = _build_dir(tmp_path)
    out = tmp_path / "out"
    out.mkdir()

    copy_recipe_files(str(build_dir / "build.yaml"), str(out))

    assert list(out.iterdir()) == []


def test_a_recipe_name_that_cannot_name_one_has_no_lock_file(tmp_path) -> None:
    # A name outside the recipe-name pattern never names a lock file, so a
    # crafted ``name`` cannot make the copy pick up (or escape to) another
    # file: only ``<name>.lock.yaml`` of a well-formed name is carried.
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("granite.build: {name: b, targets: {}}\n")
    (build_dir / "recipe.yaml").write_text(yaml.safe_dump({"name": "../escape"}))
    (build_dir / "escape.lock.yaml").write_text("version: 1\nsteps: {}\n")
    out = tmp_path / "out"
    out.mkdir()

    copy_recipe_files(str(build_dir / "build.yaml"), str(out))

    assert (out / "recipe.yaml").is_file()
    assert list(out.iterdir()) == [out / "recipe.yaml"]


def test_an_unparseable_recipe_copies_the_recipe_alone(tmp_path) -> None:
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("granite.build: {name: b, targets: {}}\n")
    (build_dir / "recipe.yaml").write_text("name: [unclosed\n")
    out = tmp_path / "out"
    out.mkdir()

    copy_recipe_files(str(build_dir / "build.yaml"), str(out))

    # The malformed recipe still travels: the server reports it.
    assert (out / "recipe.yaml").read_text() == "name: [unclosed\n"
    assert list(out.iterdir()) == [out / "recipe.yaml"]
