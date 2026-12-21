#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""``gb step init``: scaffolding a step that is ready to release.

Each test drives the click group with CliRunner and checks the tree the
command writes; the scaffold is also run through ``gb step check`` in a
temporary git repository, the way a step author would use it.
"""

import os
import stat
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from libgbtest.catalogue import git

from gbcli.commands.command_step import cli
from gbcommon.catalogue.definition import load_definition

pytestmark = pytest.mark.standalone

_STEP = "eval/my-step"
_STEP_DIR = "eval/my-step"
_RUN_SH = "bash/bash_scripts/my-step/run.sh"


def _invoke(args: list) -> object:
    """Run the step group with CliRunner, capturing stderr separately."""
    return CliRunner(mix_stderr=False).invoke(cli, [str(a) for a in args])


def _git_repo(directory: Path) -> Path:
    """A git repository holding everything under ``directory``, committed."""
    git(directory, "init", "-q", "-b", "main")
    git(directory, "config", "user.name", "Test")
    git(directory, "config", "user.email", "test@example.com")
    git(directory, "config", "commit.gpgsign", "false")
    git(directory, "config", "tag.gpgsign", "false")
    git(directory, "add", "-A")
    git(directory, "commit", "-q", "-m", "scaffold step")
    return directory


def test_writes_the_step_tree(tmp_path: Path) -> None:
    result = _invoke(["init", _STEP, "--dir", tmp_path])
    assert result.exit_code == 0, result.stderr
    step_dir = tmp_path / _STEP_DIR
    assert (step_dir / "definition.yaml").is_file()
    assert (step_dir / "bash" / "step.yaml").is_file()
    run_sh = step_dir / _RUN_SH
    assert run_sh.is_file()
    # The launcher refuses to run a script that is not executable.
    assert os.stat(run_sh).st_mode & stat.S_IXUSR
    # Nothing else is written (no workflow without --with-workflow).
    assert not (tmp_path / ".github").exists()
    assert f"wrote {step_dir / 'definition.yaml'}" in result.stdout


def test_the_scaffold_passes_gb_step_check(tmp_path: Path) -> None:
    assert _invoke(["init", _STEP, "--dir", tmp_path]).exit_code == 0
    repo = _git_repo(tmp_path)
    result = _invoke(["check", repo, _STEP_DIR])
    assert result.exit_code == 0, result.stderr
    assert f"first release of {_STEP} 1.0.0" in result.stdout
    assert f"ok {_STEP}@1 at {_STEP_DIR}" in result.stdout


def test_the_definition_is_a_valid_contract(tmp_path: Path) -> None:
    assert _invoke(["init", _STEP, "--dir", tmp_path]).exit_code == 0
    definition = load_definition(tmp_path / _STEP_DIR / "definition.yaml")
    assert definition.name == _STEP
    assert definition.major == 1
    assert definition.version == "1.0.0"
    # The example parameter: a described property with a default.
    assert definition.config["properties"] == {
        "example": {
            "type": "string",
            "default": "example",
            "description": "An example parameter.",
        }
    }


def test_the_step_yaml_declares_the_bash_launcher(tmp_path: Path) -> None:
    assert _invoke(["init", _STEP, "--dir", tmp_path]).exit_code == 0
    data = yaml.safe_load(
        (tmp_path / _STEP_DIR / "bash" / "step.yaml").read_text(encoding="utf-8")
    )
    assert data["name"] == "my-step"
    assert data["implements"] == f"{_STEP}@1"
    launcher = data["environment_configs"]["Bash"]["launchers"]["my-step"]
    assert launcher["type"] == "nohup"
    assert launcher["config"]["script_path"] == "run.sh"
    assert (
        data["environment_configs"]["Bash"]["monitors"]["log_monitor"]["ref"]
        == "space://monitors/bash"
    )
    # The script directory must match the step name the launcher runs.
    assert (tmp_path / _STEP_DIR / _RUN_SH).is_file()


def test_with_workflow_writes_the_release_workflow(tmp_path: Path) -> None:
    result = _invoke(["init", _STEP, "--dir", tmp_path, "--with-workflow"])
    assert result.exit_code == 0, result.stderr
    workflow = tmp_path / ".github" / "workflows" / "step-release.yml"
    assert workflow.is_file()
    text = workflow.read_text(encoding="utf-8")
    # Parses as YAML and runs the two offline commands on this step.
    data = yaml.safe_load(text)
    steps = data["jobs"]["release"]["steps"]
    run = "\n".join(step.get("run", "") for step in steps)
    assert f'gb step check "$GITHUB_WORKSPACE" "{_STEP}"' in run
    assert f'gb step release "$GITHUB_WORKSPACE" "{_STEP}"' in run
    # Marker tags or manual dispatch: the trigger is the plain v* form,
    # never the <step>/v<version> release tags gb step release creates (a
    # run on one of those would fail the check with "tag already exists").
    assert data[True]["push"]["tags"] == ["v*"]
    assert "workflow_dispatch" in data[True]
    assert "<step>/v<version>" in text
    assert "marker tag" in text
    # No secret value in the file: only the secret's name is referenced.
    assert "${{ secrets.GB_STEP_RELEASE_KEY }}" in text
    for secret in ("BEGIN PRIVATE KEY", "BEGIN EC PRIVATE KEY", "-----BEGIN"):
        assert secret not in text


def test_refuses_to_overwrite_the_step(tmp_path: Path) -> None:
    assert _invoke(["init", _STEP, "--dir", tmp_path]).exit_code == 0
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    result = _invoke(["init", _STEP, "--dir", tmp_path])
    assert result.exit_code == 1
    assert "already exists" in result.stderr
    # Nothing new was written.
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


def test_refuses_to_overwrite_the_workflow(tmp_path: Path) -> None:
    workflow = tmp_path / ".github" / "workflows" / "step-release.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("name: existing\n", encoding="utf-8")
    result = _invoke(["init", _STEP, "--dir", tmp_path, "--with-workflow"])
    assert result.exit_code == 1
    assert "already exists" in result.stderr
    # The step itself was not written either: no partial scaffold.
    assert not (tmp_path / _STEP_DIR).exists()
    assert workflow.read_text(encoding="utf-8") == "name: existing\n"


@pytest.mark.parametrize(
    "name",
    [
        "my-step",  # no category
        "a/b/c",  # more than two segments
        "Eval/my-step",  # uppercase
        "eval/-step",  # segment must start [a-z0-9]
        "eval/",
        "/my-step",
        "",
    ],
)
def test_refuses_malformed_names(tmp_path: Path, name: str) -> None:
    result = _invoke(["init", name, "--dir", tmp_path])
    assert result.exit_code == 1
    assert "step name must be <category>/<name>" in result.stderr
    assert not list(tmp_path.iterdir())


def test_dir_defaults_to_the_current_directory(tmp_path: Path) -> None:
    with CliRunner().isolated_filesystem(temp_dir=tmp_path) as cwd:
        result = CliRunner(mix_stderr=False).invoke(cli, ["init", _STEP])
        assert result.exit_code == 0, result.stderr
        assert (Path(cwd) / _STEP_DIR / "definition.yaml").is_file()
