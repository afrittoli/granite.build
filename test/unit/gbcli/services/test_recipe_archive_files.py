#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The recipe and its lock file travel with the build archive.

``gb build start`` and ``gb build validate`` copy the build directory's
``recipe.yaml`` and its ``<recipe-name>.lock.yaml`` into the build folder
that becomes the archive, the way ``build.yaml`` and ``parameters.yaml``
travel (see :func:`gbcli.services.service_build.copy_recipe_files`), and
the validation archive the server receives carries them (the submission
archive zips the whole folder; the validation archive names its files).
"""

import io
import zipfile
from base64 import b64decode
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from gbcli.services import service_build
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


def test_a_renamed_recipe_sends_the_lock_of_the_old_name(tmp_path) -> None:
    """The server refuses the build, which would otherwise run unlocked."""
    build_dir = _build_dir(tmp_path, recipe={"name": "saturday"})
    (build_dir / "friday.lock.yaml").write_text("version: 1\nsteps: {}\n")
    (build_dir / "conda.lock.yaml").write_text("packages: []\n")
    out = tmp_path / "out"
    out.mkdir()

    copy_recipe_files(str(build_dir / "build.yaml"), str(out))

    assert sorted(path.name for path in out.iterdir()) == [
        "friday.lock.yaml",
        "recipe.yaml",
    ]


def test_a_recipe_name_cannot_reach_a_file_elsewhere(tmp_path) -> None:
    # Only files beside the recipe are carried, whatever its name says.
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("granite.build: {name: b, targets: {}}\n")
    (build_dir / "recipe.yaml").write_text(yaml.safe_dump({"name": "../escape"}))
    (tmp_path / "escape.lock.yaml").write_text("version: 1\nsteps: {}\n")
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


def test_the_validation_archive_carries_the_recipe_and_its_lock(tmp_path) -> None:
    """``gb build validate`` sends the recipe files the server resolves through.

    The validation archive used to carry only ``build.yaml`` (plus the
    overrides and mappings files): the recipe and its lock that
    ``copy_recipe_files`` had copied into the build folder were dropped, so
    the server validated with no recipe at all — a locked channel step
    resolved freely and its withdrawn version was reported as a plain "no
    candidate" instead of naming the withdrawal.  The archive must carry
    them the way the submission archive (which zips the whole folder) does.
    """
    # The build folder as prepare_build_local_contents + copy_recipe_files
    # leave it: build.yaml, recipe.yaml and the recipe's lock file.
    experiment_folder = tmp_path / "experiment"
    experiment_folder.mkdir()
    (experiment_folder / "build.yaml").write_text(
        "granite.build:\n  name: eval-gate\n  targets: {}\n"
    )
    (experiment_folder / "recipe.yaml").write_text(
        yaml.safe_dump(
            {"name": "eval-gate", "steps": {"acme:eval/toy-accuracy@4": ">=4,<5"}}
        )
    )
    (experiment_folder / "eval-gate.lock.yaml").write_text("version: 1\nsteps: {}\n")

    response = MagicMock(status_code=200)
    response.json.return_value = {"errors": [], "warnings": []}
    with (
        patch("gbcli.utils.gbserver.requests.post", return_value=response) as post,
        patch.object(service_build, "get_user") as get_user,
        patch.object(
            service_build,
            "resolve_space",
            return_value={"name": "default", "git_repo_uri": "org/space"},
        ),
        patch.object(
            service_build, "server_api", return_value="http://gbserver/api/v1/builds/"
        ),
    ):
        get_user.return_value.login = "user"
        result = service_build.validate_helper(
            "token",
            True,
            str(experiment_folder),
            "eval-gate-branch",
            str(experiment_folder / "build.yaml"),
        )

    assert result is not None
    body = post.call_args.kwargs["json"]
    with zipfile.ZipFile(io.BytesIO(b64decode(body["build_archive"]))) as archive:
        names = set(archive.namelist())
    assert "build.yaml" in names
    assert "recipe.yaml" in names
    assert "eval-gate.lock.yaml" in names
