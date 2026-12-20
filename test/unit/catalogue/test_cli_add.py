#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""CLI-level tests for ``gb catalogue add`` and ``gb catalogue update``.

Each test releases a real, signed catalogue into local bare git repos with
:func:`libgbtest.catalogue.release_catalogue`, combines the release records
into a records repo, and drives the click group with CliRunner.  The tests
cover version selection, duplicate pins, the update diff, the no-op path,
comment preservation in space.yaml, and signature verification.
"""

import shutil
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from libgbtest.catalogue import (
    REPO_ROOT,
    catalogue_name,
    git,
    new_keypair,
    release_catalogue,
)

from gbcli.commands.command_catalogue import cli

pytestmark = pytest.mark.standalone

_DEMO_REPOS = REPO_ROOT / "demo" / "catalogue" / "repos"


def _invoke(args: list[str]):
    """Run the catalogue group with CliRunner, capturing stderr separately."""
    return CliRunner(mix_stderr=False).invoke(cli, args)


def _records_repo(tmp_path: Path, releases: list, name: str = "records") -> str:
    """Publish the releases' records into one bare repo; return its uri.

    Args:
        tmp_path: Scratch directory.
        releases: The released catalogues whose records to publish.
        name: Stem of the repo directory.

    Returns:
        The ``git+file://`` URI of the bare records repo.
    """
    work = tmp_path / f"{name}-src"
    work.mkdir()
    for released in releases:
        (work / f"{released.version}.json").write_bytes(released.record_json)
        (work / f"{released.version}.sig").write_text(
            released.signature, encoding="utf-8"
        )
    git(work, "init", "-q", "-b", "main")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "release records")
    bare = tmp_path / f"{name}.git"
    git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    return f"git+file://{bare}"


def _space(tmp_path: Path, text: str = "name: test\n") -> Path:
    """Write a space.yaml with ``text`` and return its path."""
    path = tmp_path / "space.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _source_copy(tmp_path: Path, name: str) -> Path:
    """Copy the demo acme-eval-steps tree to ``tmp_path/name``."""
    target = tmp_path / name
    shutil.copytree(_DEMO_REPOS / "acme-eval-steps", target)
    return target


def _add_args(space: Path, uri: str, records: str, *extra: str) -> list[str]:
    """The ``add`` arguments for a catalogue named ``acme``."""
    return [
        "add",
        str(space),
        "acme",
        "--uri",
        uri,
        "--records",
        records,
        *extra,
    ]


def _update_args(space: Path, records: str, *extra: str) -> list[str]:
    """The ``update`` arguments for a catalogue named ``acme``."""
    return ["update", str(space), "acme", "--records", records, *extra]


def test_add_picks_highest_version(tmp_path: Path) -> None:
    """add without --version pins the highest semantic version in the repo."""
    low = release_catalogue(tmp_path, version="1.0.0", key_stem="low")
    high = release_catalogue(tmp_path, version="1.2.0", key_stem="high")
    middle = release_catalogue(tmp_path, version="1.1.0", key_stem="middle")
    records = _records_repo(tmp_path, [low, high, middle])
    space = _space(tmp_path)

    result = _invoke(_add_args(space, high.uri, records))

    assert result.exit_code == 0, result.output
    entry = yaml.safe_load(space.read_text())["catalogues"][0]
    assert entry == {
        "name": "acme",
        "uri": high.uri,
        "version": "1.2.0",
        "commit": high.commit,
        "catalogue": catalogue_name(high),
        "source": high.source,
    }
    assert "1.2.0" in result.output
    assert high.commit in result.output
    assert "eval/toy-accuracy@1" in result.output
    assert "sha256:" in result.output
    assert "release was not verified" in result.output


def test_add_explicit_version(tmp_path: Path) -> None:
    """add --version pins that version even when a higher one exists."""
    low = release_catalogue(tmp_path, version="1.0.0", key_stem="low")
    high = release_catalogue(tmp_path, version="2.0.0", key_stem="high")
    records = _records_repo(tmp_path, [low, high])
    space = _space(tmp_path)

    result = _invoke(_add_args(space, low.uri, records, "--version", "1.0.0"))

    assert result.exit_code == 0, result.output
    entry = yaml.safe_load(space.read_text())["catalogues"][0]
    assert entry["version"] == "1.0.0"
    assert entry["commit"] == low.commit


def test_add_writes_the_credential(tmp_path: Path) -> None:
    """add --credential records the space secret name on the entry."""
    released = release_catalogue(tmp_path, version="1.0.0")
    records = _records_repo(tmp_path, [released])
    space = _space(tmp_path)

    result = _invoke(
        _add_args(space, released.uri, records, "--credential", "ACME_GIT_TOKEN")
    )

    assert result.exit_code == 0, result.output
    entry = yaml.safe_load(space.read_text())["catalogues"][0]
    assert entry["credential"] == "ACME_GIT_TOKEN"


def test_add_refuses_duplicate(tmp_path: Path) -> None:
    """A name that is already pinned is refused, pointing at update."""
    released = release_catalogue(tmp_path, version="1.0.0")
    records = _records_repo(tmp_path, [released])
    space = _space(tmp_path)

    first = _invoke(_add_args(space, released.uri, records))
    assert first.exit_code == 0, first.output
    before = space.read_bytes()

    second = _invoke(_add_args(space, released.uri, records))

    assert second.exit_code == 1
    assert "update" in second.stderr
    assert space.read_bytes() == before


@pytest.mark.parametrize("key_args", [["gb"], ["--as", "gb"]])
def test_add_refuses_the_reserved_gb_key(tmp_path: Path, key_args: list[str]) -> None:
    """The key 'gb' is reserved for the Granite.build project, by NAME or --as."""
    released = release_catalogue(tmp_path, version="1.0.0")
    records = _records_repo(tmp_path, [released])
    space = _space(tmp_path)
    before = space.read_bytes()

    result = _invoke(
        ["add", str(space), *key_args, "--uri", released.uri, "--records", records]
    )

    assert result.exit_code == 1
    assert "reserved" in result.stderr
    assert "Granite.build project" in result.stderr
    assert space.read_bytes() == before


def test_add_refuses_a_key_taken_by_another_entry(tmp_path: Path) -> None:
    """A --as key already filed in the space is refused, pointing at update."""
    released = release_catalogue(tmp_path, version="1.0.0")
    records = _records_repo(tmp_path, [released])
    space = _space(tmp_path)
    first = _invoke(_add_args(space, released.uri, records))
    assert first.exit_code == 0, first.output
    before = space.read_bytes()

    result = _invoke(
        [
            "add",
            str(space),
            "--uri",
            released.uri,
            "--records",
            records,
            "--as",
            "acme",
        ]
    )

    assert result.exit_code == 1
    assert "already pinned" in result.stderr
    assert "update" in result.stderr
    assert space.read_bytes() == before


def test_update_reports_changed_added_and_removed_steps(tmp_path: Path) -> None:
    """update moves the pin and diffs the old and new release records."""
    old_source = _source_copy(tmp_path, "old-source")
    old = release_catalogue(
        tmp_path, source=old_source, version="1.0.0", key_stem="old"
    )

    new_source = _source_copy(tmp_path, "new-source")
    script = new_source / "eval/toy-accuracy/bash/bash_scripts/toy-accuracy/command.sh"
    script.write_text(script.read_text(encoding="utf-8") + "\n# changed\n")
    shutil.rmtree(new_source / "eval/toy-latency")
    shutil.copytree(old_source / "eval/toy-latency", new_source / "eval/toy-new")
    new_definition = new_source / "eval/toy-new/definition.yaml"
    definition = yaml.safe_load(new_definition.read_text(encoding="utf-8"))
    definition["name"] = "eval/toy-new"
    new_definition.write_text(yaml.safe_dump(definition, sort_keys=False))
    new = release_catalogue(
        tmp_path, source=new_source, version="2.0.0", key_stem="new"
    )

    records = _records_repo(tmp_path, [old, new])
    space = _space(
        tmp_path,
        "# keep me\n"
        + yaml.safe_dump({"name": "test", "catalogues": [old.entry("acme")]}),
    )

    result = _invoke(_update_args(space, records))

    assert result.exit_code == 0, result.output
    assert "changed eval/toy-accuracy@1" in result.output
    assert "added eval/toy-new@1" in result.output
    assert "removed eval/toy-latency@1" in result.output
    entry = yaml.safe_load(space.read_text())["catalogues"][0]
    assert entry["version"] == "2.0.0"
    assert entry["commit"] == new.commit
    assert entry["uri"] == old.uri
    assert "# keep me" in space.read_text()


def test_update_is_a_noop_when_already_at_the_version(tmp_path: Path) -> None:
    """update at the pinned version and commit writes nothing."""
    released = release_catalogue(tmp_path, version="1.0.0")
    records = _records_repo(tmp_path, [released])
    space = _space(
        tmp_path,
        yaml.safe_dump({"name": "test", "catalogues": [released.entry("acme")]}),
    )
    before = space.read_bytes()

    result = _invoke(_update_args(space, records))

    assert result.exit_code == 0, result.output
    assert "already" in result.output
    assert space.read_bytes() == before


def test_update_refuses_a_changed_catalogue(tmp_path: Path) -> None:
    """update keeps the entry's catalogue: a release of another one is refused."""
    old = release_catalogue(tmp_path, version="1.0.0", key_stem="old")
    other_source = _source_copy(tmp_path, "other-source")
    catalogue_yaml = other_source / "catalogue.yaml"
    catalogue_yaml.write_text(
        catalogue_yaml.read_text(encoding="utf-8").replace(
            "name: acme-eval", "name: other-eval"
        ),
        encoding="utf-8",
    )
    new = release_catalogue(
        tmp_path,
        source=other_source,
        version="1.1.0",
        key_stem="new",
        record_source=old.source,
    )
    records = _records_repo(tmp_path, [old, new])
    space = _space(tmp_path)
    added = _invoke(_add_args(space, old.uri, records, "--version", "1.0.0"))
    assert added.exit_code == 0, added.output
    before = space.read_bytes()

    result = _invoke(_update_args(space, records))

    assert result.exit_code == 1
    assert "names catalogue other-eval" in result.stderr
    assert "not acme-eval" in result.stderr
    assert space.read_bytes() == before


def test_update_refuses_a_changed_source(tmp_path: Path) -> None:
    """update keeps the entry's source: a release from elsewhere is refused."""
    old = release_catalogue(tmp_path, version="1.0.0", key_stem="old")
    new = release_catalogue(tmp_path, version="1.1.0", key_stem="new")
    records = _records_repo(tmp_path, [old, new])
    space = _space(tmp_path)
    added = _invoke(_add_args(space, old.uri, records, "--version", "1.0.0"))
    assert added.exit_code == 0, added.output
    before = space.read_bytes()

    result = _invoke(_update_args(space, records))

    assert result.exit_code == 1
    assert "names source" in result.stderr
    assert old.source in result.stderr
    assert space.read_bytes() == before


def test_comments_outside_catalogues_survive_add_and_update(tmp_path: Path) -> None:
    """Comments on other keys are byte-for-byte unchanged by both commands."""
    old = release_catalogue(tmp_path, version="1.0.0", key_stem="old")
    new = release_catalogue(
        tmp_path, version="1.1.0", key_stem="new", record_source=old.source
    )
    records = _records_repo(tmp_path, [old, new])
    text = (
        "# top comment\n"
        "name: test\n"
        "base_uris:\n"
        "  - file:///tmp/assets  # inline comment\n"
    )
    space = _space(tmp_path, text)

    added = _invoke(_add_args(space, old.uri, records, "--version", "1.0.0"))
    assert added.exit_code == 0, added.output
    after_add = space.read_text()
    assert "# top comment\n" in after_add
    assert "  - file:///tmp/assets  # inline comment\n" in after_add

    updated = _invoke(_update_args(space, records))
    assert updated.exit_code == 0, updated.output
    after_update = space.read_text()
    assert "# top comment\n" in after_update
    assert "  - file:///tmp/assets  # inline comment\n" in after_update


def test_add_with_wrong_trust_key_fails(tmp_path: Path) -> None:
    """A --trust key that did not sign the record fails and writes nothing."""
    released = release_catalogue(tmp_path, version="1.0.0", key_stem="signer")
    records = _records_repo(tmp_path, [released])
    _private, other_public = new_keypair(tmp_path, "other")
    space = _space(tmp_path)
    before = space.read_bytes()

    result = _invoke(
        _add_args(space, released.uri, records, "--trust", f"other={other_public}")
    )

    assert result.exit_code == 1
    assert "no trusted signer" in result.stderr
    assert space.read_bytes() == before


def test_add_with_trusted_key_verifies(tmp_path: Path) -> None:
    """A matching --trust key verifies the record and names the signer."""
    released = release_catalogue(tmp_path, version="1.0.0", key_stem="signer")
    records = _records_repo(tmp_path, [released])
    space = _space(tmp_path)

    result = _invoke(
        _add_args(
            space,
            released.uri,
            records,
            "--trust",
            f"ci={released.public_key}",
        )
    )

    assert result.exit_code == 0, result.output
    assert "signed by ci" in result.output
    assert "release was not verified" not in result.output


def test_comment_above_the_key_after_catalogues_survives_update(tmp_path: Path) -> None:
    """The lines after the catalogues block, comments included, are unchanged."""
    old = release_catalogue(tmp_path, version="1.0.0", key_stem="old")
    new = release_catalogue(
        tmp_path, version="1.1.0", key_stem="new", record_source=old.source
    )
    records = _records_repo(tmp_path, [old, new])
    space = _space(tmp_path, "name: test\n")
    added = _invoke(_add_args(space, old.uri, records, "--version", "1.0.0"))
    assert added.exit_code == 0, added.output
    tail = "\n# where the environments come from\nbase_uris:\n  - file:///tmp/assets\n"
    space.write_text(space.read_text() + tail)

    updated = _invoke(_update_args(space, records))
    assert updated.exit_code == 0, updated.output
    assert space.read_text().endswith(tail)


def _pinned_space(tmp_path: Path, extra: str):
    old = release_catalogue(tmp_path, version="1.0.0", key_stem="old")
    new = release_catalogue(
        tmp_path, version="1.1.0", key_stem="new", record_source=old.source
    )
    records = _records_repo(tmp_path, [old, new])
    space = _space(tmp_path, "name: test\n")
    added = _invoke(_add_args(space, old.uri, records, "--version", "1.0.0"))
    assert added.exit_code == 0, added.output
    space.write_text(space.read_text() + extra)
    return space, records


def test_two_catalogues_keys_are_refused(tmp_path: Path) -> None:
    space, records = _pinned_space(tmp_path, "catalogues: []\n")
    before = space.read_text()
    result = _invoke(_update_args(space, records))
    assert result.exit_code != 0
    assert "more than one top-level catalogues" in result.stderr
    assert space.read_text() == before


def test_a_quoted_key_with_a_colon_after_catalogues_survives(tmp_path: Path) -> None:
    space, records = _pinned_space(tmp_path, '"registry:auth": none\n')
    result = _invoke(_update_args(space, records))
    assert result.exit_code == 0, result.output
    assert space.read_text().endswith('"registry:auth": none\n')


def test_a_null_document_is_not_corrupted(tmp_path: Path) -> None:
    old = release_catalogue(tmp_path, version="1.0.0", key_stem="old")
    records = _records_repo(tmp_path, [old])
    space = _space(tmp_path, "null\n")
    result = _invoke(_add_args(space, old.uri, records))
    assert result.exit_code != 0
    assert "nothing written" in result.stderr
    assert space.read_text() == "null\n"
