#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""CLI-level tests for ``gb step check`` and ``gb step release``.

Each test builds a small git repository holding one step, drives the click
group with CliRunner, and checks what the commands print, write and tag.
"""

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from libgbtest.catalogue import git, new_keypair

from gbcli.commands.command_step import cli
from gbcommon.catalogue.signing import verify_blob
from gbcommon.catalogue.steprelease import StepReleaseRecord

pytestmark = pytest.mark.standalone

_SOURCE = "https://git.example.com/acme/eval-steps"


def _definition(
    version: str = "1.1.0",
    major: int = 1,
    limit_type: str = "integer",
    extra_field: bool = False,
) -> dict:
    """A step definition mapping, with optional contract changes."""
    limit = {"type": limit_type, "description": "Instances per task."}
    properties: dict = {"limit": limit}
    if extra_field:
        properties["batch"] = {"type": "integer", "description": "Batch size."}
    return {
        "name": "eval/unitxt",
        "major": major,
        "version": version,
        "description": "A test step.",
        "config": {"type": "object", "properties": properties},
    }


def _repo(tmp_path: Path, name: str = "repo") -> Path:
    """A git repo holding one committed step at version 1.0.0.

    Returns the repo directory; the step lives in ``eval/unitxt``.
    """
    repo = tmp_path / name
    step = repo / "eval/unitxt"
    step.mkdir(parents=True)
    (step / "definition.yaml").write_text(
        yaml.safe_dump(_definition(version="1.0.0"), sort_keys=False),
        encoding="utf-8",
    )
    (step / "main.py").write_text("print('hello')\n", encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    # A local identity (and no signing) so commits and the annotated release
    # tags the CLI creates work regardless of the developer's git config.
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "commit.gpgsign", "false")
    git(repo, "config", "tag.gpgsign", "false")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "step")
    return repo


def _write_definition(repo: Path, definition: dict, commit: bool = True) -> None:
    """Write (and by default commit) a new definition for the step."""
    path = repo / "eval/unitxt" / "definition.yaml"
    path.write_text(yaml.safe_dump(definition, sort_keys=False), encoding="utf-8")
    if commit:
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "edit definition")


def _tag(repo: Path, version: str) -> None:
    """Create the release tag of the step for ``version`` at HEAD."""
    git(repo, "tag", "-a", f"eval/unitxt/v{version}", "-m", f"release {version}")


def _invoke(args: list):
    """Run the step group with CliRunner, capturing stderr separately."""
    return CliRunner(mix_stderr=False).invoke(cli, args)


class TestStepCheck:
    def test_first_release(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 0, result.output
        assert "first release of eval/unitxt 1.0.0" in result.output
        assert "eval/unitxt/v1.0.0" in result.output

    def test_patch_bump_after_implementation_change(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.0.0")
        _write_definition(repo, _definition(version="1.0.1"))
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 0, result.output
        assert "previous release eval/unitxt 1.0.0" in result.output

    def test_minor_bump_after_addition(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.0.0")
        _write_definition(repo, _definition(version="1.1.0", extra_field=True))
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 0, result.output

    def test_major_bump_allowed_for_addition(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.0.0")
        # A version 2.0.0 needs major 2 in the definition (the version's
        # MAJOR must equal the major field); the addition rides along.
        _write_definition(repo, _definition(version="2.0.0", major=2, extra_field=True))
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 0, result.output

    def test_refuses_patch_bump_for_breaking_change(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.0.0")
        _write_definition(repo, _definition(version="1.0.1", limit_type="string"))
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 1
        assert "requires a major bump" in result.stderr
        assert "changes type of `limit`" in result.stderr

    def test_refuses_minor_bump_for_breaking_change(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.0.0")
        _write_definition(repo, _definition(version="1.1.0", limit_type="string"))
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 1
        assert "requires a major bump" in result.stderr

    def test_major_change_of_the_major_field(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.0.0")
        _write_definition(
            repo, _definition(version="2.0.0", major=2, limit_type="string")
        )
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 0, result.output

    def test_refuses_existing_tag(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.0.0")
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 1
        assert "tag eval/unitxt/v1.0.0 already exists" in result.stderr

    def test_refuses_missing_version(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        definition = _definition(version="1.0.0")
        del definition["version"]
        _write_definition(repo, definition)
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 1
        assert "carries no version" in result.stderr

    def test_refuses_lower_version(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.1.0")
        _write_definition(repo, _definition(version="1.0.9"))
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 1
        assert "not higher than the previous release" in result.stderr

    def test_picks_highest_previous_tag(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.0.0")
        _write_definition(repo, _definition(version="1.1.0", extra_field=True))
        _tag(repo, "1.1.0")
        _write_definition(repo, _definition(version="1.1.1", extra_field=True))
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 0, result.output
        assert "previous release eval/unitxt 1.1.0" in result.output

    def test_ignores_tags_of_other_steps(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        git(repo, "tag", "-a", "eval/other/v9.0.0", "-m", "other")
        result = _invoke(["check", str(repo), "eval/unitxt"])
        assert result.exit_code == 0, result.output
        assert "first release" in result.output


class TestStepRelease:
    def test_release_first_version(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        private, public = new_keypair(tmp_path, "sign")
        out = tmp_path / "records"
        result = _invoke(
            [
                "release",
                str(repo),
                "eval/unitxt",
                "--key",
                str(private),
                "--out",
                str(out),
                "--source",
                f"{_SOURCE}.git",
            ]
        )
        assert result.exit_code == 0, result.output
        record_path = out / "eval/unitxt" / "1.0.0.json"
        signature_path = out / "eval/unitxt" / "1.0.0.sig"
        assert record_path.is_file()
        assert signature_path.is_file()
        record = StepReleaseRecord.from_json(record_path.read_bytes())
        assert record.step == "eval/unitxt"
        assert record.version == "1.0.0"
        assert record.source == _SOURCE
        assert record.commit == git(repo, "rev-parse", "HEAD")
        verify_blob(
            record_path.read_bytes(),
            signature_path.read_text(encoding="ascii").strip(),
            public.read_bytes(),
        )
        # The annotated tag exists and names the released commit.
        assert git(repo, "tag", "--list", "eval/unitxt/v1.0.0")
        assert (
            git(repo, "rev-list", "-n", "1", "eval/unitxt/v1.0.0") == record.commit
        )
        assert "tagged eval/unitxt/v1.0.0" in result.output

    def test_release_twice_refuses_the_tag(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        private, _public = new_keypair(tmp_path, "sign")
        out = tmp_path / "records"
        args = [
            "release",
            str(repo),
            "eval/unitxt",
            "--key",
            str(private),
            "--out",
            str(out),
            "--source",
            _SOURCE,
        ]
        assert _invoke(args).exit_code == 0
        result = _invoke(args)
        assert result.exit_code == 1
        assert "tag eval/unitxt/v1.0.0 already exists" in result.stderr

    def test_release_refuses_dirty_worktree(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        private, _public = new_keypair(tmp_path, "sign")
        (repo / "eval/unitxt" / "main.py").write_text(
            "print('dirty')\n", encoding="utf-8"
        )
        result = _invoke(
            [
                "release",
                str(repo),
                "eval/unitxt",
                "--key",
                str(private),
                "--out",
                str(tmp_path / "records"),
                "--source",
                _SOURCE,
            ]
        )
        assert result.exit_code == 1
        assert "working tree is dirty" in result.stderr
        # Nothing was written and no tag was created.
        assert not (tmp_path / "records/eval/unitxt/1.0.0.json").is_file()
        assert not git(repo, "tag", "--list", "eval/unitxt/v1.0.0")

    def test_release_refuses_dirty_shared_file(self, tmp_path: Path) -> None:
        # The record hashes the declared shared_files from the working tree
        # while naming HEAD as the released commit, so a modified shared
        # file outside the step directory must fail the dirty check too.
        repo = _repo(tmp_path)
        shared = repo / "common/lib.sh"
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_text("echo shared\n", encoding="utf-8")
        _write_definition(
            repo, {**_definition(version="1.0.0"), "shared_files": ["common/lib.sh"]}
        )
        shared.write_text("echo dirty\n", encoding="utf-8")
        private, _public = new_keypair(tmp_path, "sign")
        result = _invoke(
            [
                "release",
                str(repo),
                "eval/unitxt",
                "--key",
                str(private),
                "--out",
                str(tmp_path / "records"),
                "--source",
                _SOURCE,
            ]
        )
        assert result.exit_code == 1
        assert "working tree is dirty" in result.stderr
        assert not git(repo, "tag", "--list", "eval/unitxt/v1.0.0")

    def test_release_shared_file_pathspec_magic_name(self, tmp_path: Path) -> None:
        # A shared file whose name git would read as pathspec magic must be
        # dirty-checked literally: the plain pathspec ':(glob)common/lib.sh'
        # matches the path 'common/lib.sh', not the file of that literal
        # name, so its modification would be signed as uncommitted content.
        repo = _repo(tmp_path)
        shared = repo / ":(glob)common/lib.sh"
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_text("echo shared\n", encoding="utf-8")
        _write_definition(
            repo,
            {
                **_definition(version="1.0.0"),
                "shared_files": [":(glob)common/lib.sh"],
            },
        )
        shared.write_text("echo dirty\n", encoding="utf-8")
        private, _public = new_keypair(tmp_path, "sign")
        result = _invoke(
            [
                "release",
                str(repo),
                "eval/unitxt",
                "--key",
                str(private),
                "--out",
                str(tmp_path / "records"),
                "--source",
                _SOURCE,
            ]
        )
        assert result.exit_code == 1
        assert "working tree is dirty" in result.stderr

    def test_release_refuses_step_dir_with_pathspec_magic(
        self, tmp_path: Path
    ) -> None:
        # A step dir starting with ':' is git pathspec magic (and a
        # backslash a Windows separator): both are refused outright, so the
        # dirty check can never be retargeted at another path.
        repo = _repo(tmp_path)
        private, _public = new_keypair(tmp_path, "sign")
        for step_dir in (":(glob)eval/unitxt", "a\\..\\b"):
            result = _invoke(
                [
                    "release",
                    str(repo),
                    step_dir,
                    "--key",
                    str(private),
                    "--out",
                    str(tmp_path / "records"),
                    "--source",
                    _SOURCE,
                ]
            )
            assert result.exit_code == 1
            assert "step dir must be" in result.stderr

    def test_release_refuses_wrong_bump(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        _tag(repo, "1.0.0")
        _write_definition(repo, _definition(version="1.0.1", limit_type="string"))
        private, _public = new_keypair(tmp_path, "sign")
        result = _invoke(
            [
                "release",
                str(repo),
                "eval/unitxt",
                "--key",
                str(private),
                "--out",
                str(tmp_path / "records"),
                "--source",
                _SOURCE,
            ]
        )
        assert result.exit_code == 1
        assert "requires a major bump" in result.stderr

    def test_release_source_defaults_to_origin(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        origin = tmp_path / "origin.git"
        git(tmp_path, "clone", "-q", "--bare", str(repo), str(origin))
        git(repo, "remote", "add", "origin", str(origin))
        private, _public = new_keypair(tmp_path, "sign")
        out = tmp_path / "records"
        result = _invoke(
            [
                "release",
                str(repo),
                "eval/unitxt",
                "--key",
                str(private),
                "--out",
                str(out),
            ]
        )
        assert result.exit_code == 0, result.output
        record = StepReleaseRecord.from_json(
            (out / "eval/unitxt" / "1.0.0.json").read_bytes()
        )
        assert record.source == f"file://{origin.with_suffix('')}"

    def test_release_without_source_or_remote_fails(self, tmp_path: Path) -> None:
        repo = _repo(tmp_path)
        private, _public = new_keypair(tmp_path, "sign")
        result = _invoke(
            [
                "release",
                str(repo),
                "eval/unitxt",
                "--key",
                str(private),
                "--out",
                str(tmp_path / "records"),
            ]
        )
        assert result.exit_code == 1
        assert "no --source" in result.stderr
