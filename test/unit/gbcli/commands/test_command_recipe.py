#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""``gb recipe lock``: resolving a recipe's channel steps into its lock file.

The command is driven with :class:`click.testing.CliRunner` against the
REST client helper patched at ``gbcli.utils.gbserver`` (the same seam the
other CLI command tests use).
"""

from pathlib import Path
from unittest.mock import patch

import pytest
import requests
import yaml
from click.testing import CliRunner

from gbcli.commands.command_recipe import cli
from gbcli.utils import gbcredentials as gbcredentials_module
from gbcli.utils import gbserver as gbserver_client
from gbcli.utils.gbserver_errors import GBServerHTTPError
from gbcommon.catalogue.lockfile import LockEntry, LockFile, dump_lock, parse_lock

pytestmark = pytest.mark.standalone

REF = "acme:eval/score@2"
OTHER = "acme:eval/judge@1"

_STEP = {
    "version": "2.4.1",
    "commit": "a" * 40,
    "content_hash": "sha256:" + "b" * 64,
    "repository": "git+file:///acme/eval-steps",
}
_OTHER_STEP = {
    "version": "1.2.0",
    "commit": "c" * 40,
    "content_hash": "sha256:" + "d" * 64,
    "repository": "git+file:///acme/eval-steps",
}


def _invoke(args):
    return CliRunner(mix_stderr=False).invoke(cli, [str(a) for a in args])


@pytest.fixture(name="token")
def _token():
    with patch.object(gbcredentials_module, "get_user_token", return_value="token"):
        yield "token"


def _recipe_dir(
    tmp_path: Path, steps=None, lock: LockFile = None, name="recipe"
) -> Path:
    """A recipe directory using one channel step reference."""
    recipe_dir = tmp_path / name
    recipe_dir.mkdir()
    (recipe_dir / "recipe.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "eval-smoke",
                "steps": steps if steps is not None else {REF: ">=2.4"},
            }
        )
    )
    if lock is not None:
        (recipe_dir / "eval-smoke.lock.yaml").write_text(dump_lock(lock))
    return recipe_dir


def _other_entry() -> LockEntry:
    return LockEntry(**_OTHER_STEP)


def _server_response(steps=None):
    return {
        "space": "demo",
        "recipe": "eval-smoke",
        "steps": steps if steps is not None else {REF: dict(_STEP)},
    }


def test_lock_writes_the_lock_file(tmp_path, token) -> None:
    recipe_dir = _recipe_dir(tmp_path)
    with patch.object(
        gbserver_client, "recipe_lock_resolve", return_value=_server_response()
    ) as resolve:
        result = _invoke(["lock", recipe_dir, "--space", "demo"])

    assert result.exit_code == 0, result.stderr
    resolve.assert_called_once_with(token, "demo", "eval-smoke", {REF: ">=2.4"})
    assert f"{REF} 2.4.1" in result.stdout
    assert "wrote" in result.stdout
    lock = parse_lock(yaml.safe_load((recipe_dir / "eval-smoke.lock.yaml").read_text()))
    assert lock.steps == {
        REF: LockEntry(
            version="2.4.1",
            commit="a" * 40,
            content_hash="sha256:" + "b" * 64,
            repository="git+file:///acme/eval-steps",
        )
    }


def test_lock_updates_an_existing_lock_and_keeps_its_other_entries(
    tmp_path, token
) -> None:
    stale = dict(_STEP, version="2.3.0")
    recipe_dir = _recipe_dir(
        tmp_path,
        steps={REF: ">=2.4", OTHER: ">=1"},
        lock=LockFile(steps={REF: LockEntry(**stale), OTHER: _other_entry()}),
    )
    with patch.object(
        gbserver_client,
        "recipe_lock_resolve",
        return_value=_server_response({REF: dict(_STEP), OTHER: dict(_OTHER_STEP)}),
    ):
        result = _invoke(["lock", recipe_dir, "--space", "demo"])

    assert result.exit_code == 0, result.stderr
    lock = parse_lock(yaml.safe_load((recipe_dir / "eval-smoke.lock.yaml").read_text()))
    # The stale entry is replaced; the untouched one is carried over.
    assert lock.steps[REF].version == "2.4.1"
    assert lock.steps[OTHER] == _other_entry()


def test_lock_check_exits_1_when_the_lock_file_would_change(tmp_path, token) -> None:
    recipe_dir = _recipe_dir(tmp_path)
    with patch.object(
        gbserver_client, "recipe_lock_resolve", return_value=_server_response()
    ):
        result = _invoke(["lock", recipe_dir, "--space", "demo", "--check"])
    assert result.exit_code == 1
    assert "would change" in result.stderr
    assert not (recipe_dir / "eval-smoke.lock.yaml").exists()

    # A stale (but in-range) lock file would change too.
    recipe_dir = _recipe_dir(
        tmp_path,
        lock=LockFile(steps={REF: LockEntry(**dict(_STEP, version="2.4.0"))}),
        name="recipe-stale",
    )
    with patch.object(
        gbserver_client, "recipe_lock_resolve", return_value=_server_response()
    ):
        result = _invoke(["lock", recipe_dir, "--space", "demo", "--check"])
    assert result.exit_code == 1
    assert "would change" in result.stderr
    # Nothing was written: the stale file still stands.
    lock = parse_lock(yaml.safe_load((recipe_dir / "eval-smoke.lock.yaml").read_text()))
    assert lock.steps[REF].version == "2.4.0"


def test_lock_check_refuses_a_lock_outside_the_requirement(tmp_path, token) -> None:
    # The lock pins 2.3.0, the recipe requires >=2.4: --check refuses it
    # naming the requirement, before any server call.
    recipe_dir = _recipe_dir(
        tmp_path, lock=LockFile(steps={REF: LockEntry(**dict(_STEP, version="2.3.0"))})
    )
    with patch.object(
        gbserver_client, "recipe_lock_resolve", return_value=_server_response()
    ) as resolve:
        result = _invoke(["lock", recipe_dir, "--space", "demo", "--check"])

    assert result.exit_code == 1
    assert "outside the recipe's requirement" in result.stderr
    assert "update the lock" in result.stderr
    resolve.assert_not_called()


def test_lock_updates_a_stale_lock_outside_the_requirement(tmp_path, token) -> None:
    # Without --check the same stale lock is re-resolved and rewritten,
    # which is how an out-of-range entry is fixed.
    recipe_dir = _recipe_dir(
        tmp_path, lock=LockFile(steps={REF: LockEntry(**dict(_STEP, version="2.3.0"))})
    )
    with patch.object(
        gbserver_client, "recipe_lock_resolve", return_value=_server_response()
    ):
        result = _invoke(["lock", recipe_dir, "--space", "demo"])

    assert result.exit_code == 0, result.stderr
    lock = parse_lock(yaml.safe_load((recipe_dir / "eval-smoke.lock.yaml").read_text()))
    assert lock.steps[REF].version == "2.4.1"


def test_lock_drops_an_entry_the_recipe_does_not_name(tmp_path, token) -> None:
    # Write mode repairs a stale lock: the entry is dropped and printed.
    recipe_dir = _recipe_dir(
        tmp_path, lock=LockFile(steps={REF: LockEntry(**_STEP), OTHER: _other_entry()})
    )
    with patch.object(
        gbserver_client, "recipe_lock_resolve", return_value=_server_response()
    ):
        result = _invoke(["lock", recipe_dir, "--space", "demo"])

    assert result.exit_code == 0, result.stderr
    assert f"dropped {OTHER}" in result.stdout
    lock = parse_lock(yaml.safe_load((recipe_dir / "eval-smoke.lock.yaml").read_text()))
    assert set(lock.steps) == {REF}


def test_lock_check_refuses_an_entry_the_recipe_does_not_name(tmp_path, token) -> None:
    # --check still refuses the stale entry, and writes nothing.
    recipe_dir = _recipe_dir(
        tmp_path, lock=LockFile(steps={REF: LockEntry(**_STEP), OTHER: _other_entry()})
    )
    with patch.object(
        gbserver_client, "recipe_lock_resolve", return_value=_server_response()
    ) as resolve:
        result = _invoke(["lock", recipe_dir, "--space", "demo", "--check"])

    assert result.exit_code == 1
    assert "does not name" in result.stderr
    assert OTHER in result.stderr
    assert "update the lock" in result.stderr
    resolve.assert_not_called()


def test_lock_check_exits_0_when_the_lock_file_is_up_to_date(tmp_path, token) -> None:
    recipe_dir = _recipe_dir(tmp_path, lock=LockFile(steps={REF: LockEntry(**_STEP)}))
    with patch.object(
        gbserver_client, "recipe_lock_resolve", return_value=_server_response()
    ):
        result = _invoke(["lock", recipe_dir, "--space", "demo", "--check"])

    assert result.exit_code == 0, result.stderr
    assert "up to date" in result.stdout


def test_lock_reports_server_errors(tmp_path, token) -> None:
    recipe_dir = _recipe_dir(tmp_path)
    error = GBServerHTTPError(400, "space 'demo' subscribes to no channel 'acme'")
    with patch.object(gbserver_client, "recipe_lock_resolve", side_effect=error):
        result = _invoke(["lock", recipe_dir, "--space", "demo"])

    assert result.exit_code == 1
    assert "cannot resolve the channel steps of recipe 'eval-smoke'" in result.stderr
    assert "subscribes to no channel" in result.stderr


def test_lock_reports_a_connection_failure(tmp_path, token) -> None:
    recipe_dir = _recipe_dir(tmp_path)
    with (
        patch.object(
            gbserver_client,
            "recipe_lock_resolve",
            side_effect=requests.ConnectionError("refused"),
        ),
        patch(
            "gbcli.utils.context.server_url",
            return_value="https://gb.example.com",
        ),
    ):
        result = _invoke(["lock", recipe_dir, "--space", "demo"])

    assert result.exit_code == 1
    assert "cannot connect to gbserver at https://gb.example.com" in result.stderr


def test_lock_refuses_a_malformed_recipe(tmp_path) -> None:
    recipe_dir = tmp_path / "recipe"
    recipe_dir.mkdir()
    (recipe_dir / "recipe.yaml").write_text(
        yaml.safe_dump({"name": "eval-smoke", "steps": {"eval/score@2": ">=2"}})
    )
    result = _invoke(["lock", recipe_dir, "--space", "demo"])

    assert result.exit_code == 1
    assert "error:" in result.stderr


def test_lock_without_a_recipe_file(tmp_path) -> None:
    recipe_dir = tmp_path / "recipe"
    recipe_dir.mkdir()
    result = _invoke(["lock", recipe_dir, "--space", "demo"])

    assert result.exit_code == 1
    assert "recipe.yaml" in result.stderr


def test_lock_with_no_channel_steps_writes_nothing(tmp_path, token) -> None:
    recipe_dir = _recipe_dir(tmp_path, steps={})
    with patch.object(
        gbserver_client, "recipe_lock_resolve", return_value=_server_response({})
    ) as resolve:
        result = _invoke(["lock", recipe_dir, "--space", "demo"])

    assert result.exit_code == 0, result.stderr
    assert "uses no channel steps" in result.stdout
    resolve.assert_not_called()
    assert not (recipe_dir / "eval-smoke.lock.yaml").exists()
