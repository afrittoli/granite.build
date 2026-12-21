#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for ``gb channel init``.

The command is driven with :class:`click.testing.CliRunner` and checked
against what it writes: a channel.yaml that parses with
:mod:`gbcommon.catalogue.channel`, a signing key pair whose private key is
kept out of git, and a README skeleton.
"""

import stat
from pathlib import Path
from typing import Optional

import pytest
from click.testing import CliRunner

from gbcli.commands.command_channel import cli
from gbcommon.catalogue.channel import load_channel_index
from gbcommon.catalogue.signing import public_key_fingerprint

pytestmark = pytest.mark.standalone


def _invoke(args: list):
    """Run the channel group with CliRunner, capturing stderr separately."""
    return CliRunner(mix_stderr=False).invoke(cli, args)


def _init(name: str = "acme", directory: Optional[Path] = None) -> object:
    """Run ``channel init`` for ``name`` in ``directory``."""
    args = ["init", name]
    if directory is not None:
        args += ["--dir", str(directory)]
    return _invoke(args)


def test_init_writes_a_parsable_index(tmp_path: Path) -> None:
    result = _init(directory=tmp_path)
    assert result.exit_code == 0, result.output
    index = load_channel_index(tmp_path)
    assert index.channel == "acme"
    assert index.repositories == ()
    assert "channel acme" in result.output


def test_init_generates_the_signing_keys(tmp_path: Path) -> None:
    result = _init(directory=tmp_path)
    assert result.exit_code == 0, result.output
    private = tmp_path / ".keys" / "acme.pem"
    assert private.is_file()
    assert stat.S_IMODE(private.stat().st_mode) == 0o600
    fingerprint = public_key_fingerprint(
        (tmp_path / ".keys" / "acme.pub").read_bytes()
    )
    published = tmp_path / "keys" / f"{fingerprint}.pem"
    assert published.is_file()
    assert public_key_fingerprint(published.read_bytes()) == fingerprint
    assert str(published) in result.output


def test_init_keys_sign_the_index(tmp_path: Path) -> None:
    """The generated key pair signs and verifies the written index."""
    assert _init(directory=tmp_path).exit_code == 0
    private = tmp_path / ".keys" / "acme.pem"
    fingerprint = public_key_fingerprint((tmp_path / ".keys" / "acme.pub").read_bytes())
    public = tmp_path / "keys" / f"{fingerprint}.pem"
    result = _invoke(["sign", str(tmp_path), "--key", str(private)])
    assert result.exit_code == 0, result.output
    result = _invoke(["verify", str(tmp_path), "--trust", str(public)])
    assert result.exit_code == 0, result.output
    assert "verified channel acme" in result.output


def test_init_keeps_the_private_key_out_of_git(tmp_path: Path) -> None:
    assert _init(directory=tmp_path).exit_code == 0
    gitignore = (tmp_path / ".gitignore").read_text(encoding="utf-8")
    assert ".keys/" in gitignore.splitlines()


def test_init_extends_an_existing_gitignore(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    assert _init(directory=tmp_path).exit_code == 0
    lines = (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "build/" in lines
    assert ".keys/" in lines


def test_init_writes_a_readme_skeleton(tmp_path: Path) -> None:
    assert _init(directory=tmp_path).exit_code == 0
    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert "repositories" in readme
    assert "gb step release" in readme
    assert "gb channel sign" in readme


def test_init_leaves_an_existing_readme_alone(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("keep me\n", encoding="utf-8")
    assert _init(directory=tmp_path).exit_code == 0
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "keep me\n"


def test_init_creates_the_directory(tmp_path: Path) -> None:
    root = tmp_path / "channels" / "acme"
    result = _init(directory=root)
    assert result.exit_code == 0, result.output
    assert (root / "channel.yaml").is_file()


def test_init_defaults_to_the_current_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = _init()
    assert result.exit_code == 0, result.output
    assert load_channel_index(tmp_path).channel == "acme"


def test_init_refuses_to_overwrite_an_index(tmp_path: Path) -> None:
    assert _init(directory=tmp_path).exit_code == 0
    private = tmp_path / ".keys" / "acme.pem"
    before = private.read_bytes()
    index_before = (tmp_path / "channel.yaml").read_bytes()
    result = _init(directory=tmp_path)
    assert result.exit_code == 1
    assert "refusing to overwrite" in result.stderr
    assert (tmp_path / "channel.yaml").read_bytes() == index_before
    # The refusal happens before anything else is touched.
    assert private.read_bytes() == before


def test_init_refuses_a_bad_name(tmp_path: Path) -> None:
    result = _init(name="Acme", directory=tmp_path)
    assert result.exit_code == 1
    assert "must match" in result.stderr
    assert not (tmp_path / "channel.yaml").exists()
    assert not (tmp_path / ".keys").exists()
