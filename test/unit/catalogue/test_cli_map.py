#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""CLI-level tests for ``gb catalogue map`` and ``gb catalogue unmap``."""

import pytest
import yaml
from pathlib import Path
from click.testing import CliRunner

from gbcli.commands.command_catalogue import cli


pytestmark = pytest.mark.standalone


def _invoke(args: list[str]):
    """Run the catalogue group with CliRunner, capturing stderr separately."""
    return CliRunner(mix_stderr=False).invoke(cli, args)


def _space(tmp_path: Path, text: str = "name: test\n") -> Path:
    """Write a space.yaml with ``text`` and return its path."""
    path = tmp_path / "space.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_map_adds_mapping(tmp_path: Path):
    """map adds a namespace mapping to catalogue_mappings."""
    space = _space(tmp_path, "name: test\ncatalogues:\n  - name: acme\n    catalogue: acme-eval\n    uri: git+https://example.com/acme/eval-steps\n    version: 1.0.0\n    commit: aaaa\n")

    result = _invoke(["map", str(space), "acme-eval", "acme"])

    assert result.exit_code == 0, result.stderr
    data = yaml.safe_load(space.read_text())
    assert data["catalogue_mappings"] == {"acme-eval": "acme"}
    assert "mapped acme-eval -> acme" in result.output


def test_map_updates_existing_mapping(tmp_path: Path):
    """map updates an existing namespace mapping."""
    space = _space(tmp_path, "name: test\ncatalogues:\n  - name: acme\n    catalogue: acme-eval\n    uri: git+https://example.com/acme/eval-steps\n    version: 1.0.0\n    commit: aaaa\n  - name: other\n    catalogue: other-cat\n    uri: git+https://example.com/other/steps\n    version: 1.0.0\n    commit: bbbb\ncatalogue_mappings:\n  acme-eval: acme\n")

    result = _invoke(["map", str(space), "acme-eval", "other"])

    assert result.exit_code == 0, result.stderr
    data = yaml.safe_load(space.read_text())
    assert data["catalogue_mappings"] == {"acme-eval": "other"}
    assert "mapped acme-eval -> other" in result.output


def test_map_preserves_other_keys(tmp_path: Path):
    """map preserves other keys in space.yaml."""
    text = (
        "# top comment\n"
        "name: test\n"
        "base_uris:\n"
        "  - file:///tmp/assets\n"
        "catalogues:\n"
        "  - name: acme\n"
        "    catalogue: acme-eval\n"
        "    uri: git+https://example.com/acme/eval-steps\n"
        "    version: 1.0.0\n"
        "    commit: aaaa\n"
        "  - name: other\n"
        "    catalogue: other-cat\n"
        "    uri: git+https://example.com/other/steps\n"
        "    version: 1.0.0\n"
        "    commit: bbbb\n"
        "catalogue_mappings:\n"
        "  other-cat: other\n"
    )
    space = _space(tmp_path, text)

    result = _invoke(["map", str(space), "acme-eval", "acme"])

    assert result.exit_code == 0, result.stderr
    after = space.read_text()
    assert "# top comment\n" in after
    assert "base_uris:\n  - file:///tmp/assets\n" in after
    assert "other-cat: other" in after
    assert "acme-eval: acme" in after


def test_map_refuses_reserved_gb_namespace(tmp_path: Path):
    """map refuses the reserved 'gb' namespace."""
    space = _space(tmp_path)
    before = space.read_bytes()

    result = _invoke(["map", str(space), "gb", "acme"])

    assert result.exit_code == 1
    assert "reserved" in result.stderr
    assert "Granite.build project" in result.stderr
    assert space.read_bytes() == before


def test_map_refuses_the_reserved_gb_target(tmp_path: Path):
    """map refuses a target keyed 'gb': no entry may be keyed it."""
    space = _space(
        tmp_path,
        "name: test\ncatalogues:\n  - name: acme\n    catalogue: acme-eval\n"
        "    uri: git+https://example.com/acme/eval-steps\n"
        "    version: 1.0.0\n    commit: aaaa\n",
    )
    before = space.read_bytes()

    result = _invoke(["map", str(space), "acme-eval", "gb"])

    assert result.exit_code == 1
    assert "not a catalogue key in this space" in result.stderr
    assert space.read_bytes() == before


def test_map_refuses_invalid_namespace(tmp_path: Path):
    """map refuses an invalid namespace."""
    space = _space(tmp_path)
    before = space.read_bytes()

    result = _invoke(["map", str(space), "Invalid_Name", "acme"])

    assert result.exit_code == 1
    assert "invalid catalogue namespace" in result.stderr
    assert space.read_bytes() == before


def test_map_refuses_invalid_target(tmp_path: Path):
    """map refuses an invalid target."""
    space = _space(tmp_path)
    before = space.read_bytes()

    result = _invoke(["map", str(space), "acme-eval", "invalid target"])

    assert result.exit_code == 1
    assert "invalid mapping target" in result.stderr
    assert space.read_bytes() == before


def test_map_refuses_target_not_in_space(tmp_path: Path):
    """map refuses a target that is not a catalogue key in the space and not a URI."""
    space = _space(tmp_path, "name: test\ncatalogues:\n  - name: acme\n    catalogue: acme-eval\n    uri: git+https://example.com/acme/eval-steps\n    version: 1.0.0\n    commit: aaaa\n")
    before = space.read_bytes()

    result = _invoke(["map", str(space), "acme-eval", "nonexistent"])

    assert result.exit_code == 1
    assert "not a catalogue key in this space" in result.stderr
    assert space.read_bytes() == before


def test_map_accepts_source_uri_target(tmp_path: Path):
    """map accepts a source URI as target even if not in space."""
    space = _space(tmp_path, "name: test\ncatalogues:\n  - name: acme\n    catalogue: acme-eval\n    uri: git+https://example.com/acme/eval-steps\n    version: 1.0.0\n    commit: aaaa\n")

    result = _invoke(["map", str(space), "acme-eval", "https://github.com/other/repo"])

    assert result.exit_code == 0, result.stderr
    data = yaml.safe_load(space.read_text())
    assert data["catalogue_mappings"] == {"acme-eval": "https://github.com/other/repo"}


def test_unmap_removes_mapping(tmp_path: Path):
    """unmap removes a namespace mapping."""
    space = _space(tmp_path, "name: test\ncatalogues:\n  - name: acme\n    catalogue: acme-eval\n    uri: git+https://example.com/acme/eval-steps\n    version: 1.0.0\n    commit: aaaa\n  - name: other\n    catalogue: other-cat\n    uri: git+https://example.com/other/steps\n    version: 1.0.0\n    commit: bbbb\ncatalogue_mappings:\n  acme-eval: acme\n  other-cat: other\n")

    result = _invoke(["unmap", str(space), "acme-eval"])

    assert result.exit_code == 0, result.stderr
    data = yaml.safe_load(space.read_text())
    assert data["catalogue_mappings"] == {"other-cat": "other"}
    assert "unmapped acme-eval" in result.output


def test_unmap_removes_last_mapping_removes_key(tmp_path: Path):
    """unmap removes the catalogue_mappings key when empty."""
    space = _space(tmp_path, "name: test\ncatalogue_mappings:\n  acme-eval: acme\n")

    result = _invoke(["unmap", str(space), "acme-eval"])

    assert result.exit_code == 0, result.stderr
    data = yaml.safe_load(space.read_text())
    assert "catalogue_mappings" not in data


def test_unmap_refuses_absent_namespace(tmp_path: Path):
    """unmap refuses an absent namespace."""
    space = _space(tmp_path, "name: test\ncatalogue_mappings:\n  other-cat: other\n")
    before = space.read_bytes()

    result = _invoke(["unmap", str(space), "acme-eval"])

    assert result.exit_code == 1
    assert "is not mapped" in result.stderr
    assert space.read_bytes() == before


def test_unmap_refuses_invalid_namespace(tmp_path: Path):
    """unmap refuses an invalid namespace."""
    space = _space(tmp_path, "name: test\ncatalogue_mappings:\n  acme-eval: acme\n")
    before = space.read_bytes()

    result = _invoke(["unmap", str(space), "Invalid_Name"])

    assert result.exit_code == 1
    assert "invalid catalogue namespace" in result.stderr
    assert space.read_bytes() == before


def test_unmap_preserves_other_keys(tmp_path: Path):
    """unmap preserves other keys in space.yaml."""
    text = (
        "# top comment\n"
        "name: test\n"
        "base_uris:\n"
        "  - file:///tmp/assets\n"
        "catalogues:\n"
        "  - name: acme\n"
        "    catalogue: acme-eval\n"
        "    uri: git+https://example.com/acme/eval-steps\n"
        "    version: 1.0.0\n"
        "    commit: aaaa\n"
        "  - name: other\n"
        "    catalogue: other-cat\n"
        "    uri: git+https://example.com/other/steps\n"
        "    version: 1.0.0\n"
        "    commit: bbbb\n"
        "catalogue_mappings:\n"
        "  acme-eval: acme\n"
        "  other-cat: other\n"
    )
    space = _space(tmp_path, text)

    result = _invoke(["unmap", str(space), "acme-eval"])

    assert result.exit_code == 0, result.stderr
    after = space.read_text()
    data = yaml.safe_load(after)
    assert "catalogue_mappings" in data
    assert "acme-eval" not in data["catalogue_mappings"]
    assert data["catalogue_mappings"]["other-cat"] == "other"
    # The catalogue entries should still be there
    assert any(e.get("catalogue") == "acme-eval" for e in data["catalogues"])
    # Comments and other keys preserved
    assert "# top comment\n" in after
    assert "base_uris:\n  - file:///tmp/assets\n" in after
