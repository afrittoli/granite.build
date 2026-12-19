#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for catalogue lookup in ``SpaceURI`` (``space://steps/...``)."""

from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlparse

import pytest
import yaml
from libgbtest.catalogue import release_catalogue

from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.catalogue import (
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
    parse_catalogue_entries,
)
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings


def _make_catalogue(
    root: Path,
    name: str,
    steps: Dict[str, Dict[int, Dict[str, List[str]]]],
    marker: str = "",
) -> Path:
    """Write a catalogue: ``steps[step name][major][impl dir] -> env classes``."""
    root.mkdir(parents=True)
    (root / "catalogue.yaml").write_text(f"name: {name}\nversion: 1.0.0\n")
    for step, majors in steps.items():
        step_dir = root / step
        step_dir.mkdir(parents=True)
        multi = len(majors) > 1
        for major, impls in majors.items():
            definition = yaml.safe_dump(
                {
                    "name": step,
                    "major": major,
                    "description": "A test step.",
                    "config": {"type": "object"},
                    "inputs": {},
                    "outputs": {},
                }
            )
            if multi:
                (step_dir / "definitions").mkdir(exist_ok=True)
                (step_dir / "definitions" / f"v{major}.yaml").write_text(definition)
            else:
                (step_dir / "definition.yaml").write_text(definition)
            for impl, classes in impls.items():
                impl_dir = step_dir / (f"{impl}-v{major}" if multi else impl)
                impl_dir.mkdir()
                (impl_dir / "step.yaml").write_text(
                    yaml.safe_dump(
                        {
                            "name": step.rsplit("/", 1)[-1],
                            "version": "v1",
                            "type": "custom",
                            "implements": f"{step}@{major}",
                            "environment_configs": {c: {} for c in classes},
                        }
                    )
                )
                (impl_dir / "marker.txt").write_text(f"{marker or name}:{impl}:{major}")
    return root


def _pool(tmp_path: Path, *roots: Path) -> CataloguePool:
    entries = parse_catalogue_entries(
        [{"name": r.name, "uri": f"file://{r}"} for r in roots]
    )
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    return CataloguePool(entries, CatalogueResolver(settings))


def _base(tmp_path: Path, *step_names: str) -> Path:
    base = tmp_path / "base"
    for step in step_names:
        (base / "steps" / step).mkdir(parents=True)
        (base / "steps" / step / "step.yaml").write_text(
            yaml.safe_dump({"name": step, "environment_configs": {"Bash": {}}})
        )
        (base / "steps" / step / "marker.txt").write_text(f"base:{step}")
    return base


def _use(base: Path, pool: Optional[CataloguePool]) -> None:
    SpaceURI.set_baseuris([f"file://{base}"], {})
    if pool is not None:
        SpaceURI.set_catalogues(pool)


def _resolve(uri: str, env: str = "Bash") -> Path:
    with SpaceURI.with_current_env_class_name(env):
        resolved = URI.get_uri(uri)
    return Path(urlparse(resolved.uri.geturl()).path)


def _marker(path: Path) -> str:
    return (path / "marker.txt").read_text()


@pytest.fixture(autouse=True)
def _reset_space_uri():
    yield
    SpaceURI.set_baseuris(["file:"], {})


def test_catalogue_is_searched_before_base_uris(tmp_path):
    cat = _make_catalogue(
        tmp_path / "acme", "acme", {"eval/toy": {1: {"bash": ["Bash"]}}}
    )
    base = _base(tmp_path, "eval/toy", "only-in-base")
    _use(base, _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/eval/toy")) == "acme:bash:1"
    # a step no catalogue has still comes from base_uris, exactly as today
    assert _marker(_resolve("space://steps/only-in-base")) == "base:only-in-base"


def test_without_catalogues_base_uris_resolve_as_today(tmp_path):
    base = _base(tmp_path, "eval/toy")
    _use(base, None)
    assert _marker(_resolve("space://steps/eval/toy")) == "base:eval/toy"


def test_first_catalogue_in_the_list_wins(tmp_path):
    one = _make_catalogue(tmp_path / "one", "one", {"s": {1: {"bash": ["Bash"]}}})
    two = _make_catalogue(tmp_path / "two", "two", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, one, two))
    assert _marker(_resolve("space://steps/s")) == "one:bash:1"
    _use(_base(tmp_path), _pool(tmp_path, two, one))
    assert _marker(_resolve("space://steps/s")) == "two:bash:1"


def test_later_catalogue_serves_what_the_first_lacks(tmp_path):
    one = _make_catalogue(tmp_path / "one", "one", {"a": {1: {"bash": ["Bash"]}}})
    two = _make_catalogue(tmp_path / "two", "two", {"b": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, one, two))
    assert _marker(_resolve("space://steps/b")) == "two:bash:1"


def test_highest_major_without_at_major(tmp_path):
    cat = _make_catalogue(
        tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}, 2: {"bash": ["Bash"]}}}
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/s")) == "acme:bash:2"
    assert _marker(_resolve("space://steps/s@1")) == "acme:bash:1"
    assert _marker(_resolve("space://steps/s@2")) == "acme:bash:2"


def test_major_is_matched_per_catalogue_in_order(tmp_path):
    one = _make_catalogue(tmp_path / "one", "one", {"s": {1: {"bash": ["Bash"]}}})
    two = _make_catalogue(tmp_path / "two", "two", {"s": {2: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, one, two))
    assert _marker(_resolve("space://steps/s")) == "one:bash:1"  # first catalogue wins
    assert _marker(_resolve("space://steps/s@2")) == "two:bash:2"


def test_unknown_major_is_an_error_naming_the_catalogue(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    # even though base_uris has a step of that name: the catalogue has it, at no such major
    _use(_base(tmp_path, "s"), _pool(tmp_path, cat))
    with pytest.raises(ValueError, match="no major 3") as err:
        _resolve("space://steps/s@3")
    assert isinstance(err.value, CatalogueError) and "'acme'" in str(err.value)


def test_malformed_major(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, cat))
    with pytest.raises(ValueError, match="Invalid step major"):
        _resolve("space://steps/s@x")


def test_implementation_follows_the_active_environment(tmp_path):
    cat = _make_catalogue(
        tmp_path / "acme",
        "acme",
        {"s": {1: {"bash": ["Bash"], "sky": ["Skypilot", "K8s"]}}},
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/s", "Bash")) == "acme:bash:1"
    assert _marker(_resolve("space://steps/s", "Skypilot")) == "acme:sky:1"
    assert _marker(_resolve("space://steps/s", "K8s")) == "acme:sky:1"
    with pytest.raises(ValueError, match="no implementation for environment Lsf"):
        _resolve("space://steps/s", "Lsf")


def test_more_specific_implementation_wins_and_ties_are_ambiguous(tmp_path):
    cat = _make_catalogue(
        tmp_path / "acme",
        "acme",
        {"s": {1: {"generic": ["Bash", "K8s"], "exact": ["Bash"]}}},
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/s", "Bash")) == "acme:exact:1"
    assert _marker(_resolve("space://steps/s", "K8s")) == "acme:generic:1"
    tie = _make_catalogue(
        tmp_path / "tie", "tie", {"t": {1: {"a": ["Bash"], "b": ["Bash"]}}}
    )
    _use(_base(tmp_path), _pool(tmp_path, tie))
    with pytest.raises(ValueError, match="Ambiguous space uri"):
        _resolve("space://steps/t", "Bash")


def test_implementation_must_implement_the_step_and_major(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    path = cat / "s" / "bash" / "step.yaml"
    data = yaml.safe_load(path.read_text())
    data["implements"] = "s@2"
    path.write_text(yaml.safe_dump(data))
    _use(_base(tmp_path), _pool(tmp_path, cat))
    with pytest.raises(ValueError, match="no implementation"):
        _resolve("space://steps/s")


def test_resolved_step_looks_like_a_base_uri_step(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, cat))
    path = _resolve("space://steps/s")
    assert (path / "step.yaml").is_file()  # a dir holding step.yaml, as for base_uris
    assert path == cat / "s" / "bash"


def test_sub_asset_path_inside_the_implementation(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, cat))
    assert _resolve("space://steps/s/marker.txt") == cat / "s" / "bash" / "marker.txt"
    assert _resolve("space://steps/s@1/marker.txt") == cat / "s" / "bash" / "marker.txt"
    with pytest.raises(ValueError):
        _resolve("space://steps/s/../../x")


def test_set_baseuris_drops_the_previous_spaces_catalogues(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    base = _base(tmp_path, "s")
    _use(base, _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/s")) == "acme:bash:1"
    _use(base, None)
    assert _marker(_resolve("space://steps/s")) == "base:s"


def test_lineage_is_recorded_for_the_resolved_step(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path, "other"), _pool(tmp_path, cat))
    _resolve("space://steps/s")
    _resolve("space://steps/other")
    lineage = SpaceURI.catalogue_lineage("space://steps/s")
    assert lineage["catalogue"] == "acme" and lineage["step"] == "s"
    assert lineage["major"] == 1 and lineage["signer"] == "unreleased"
    assert lineage["content_hash"].startswith("sha256:")
    assert SpaceURI.catalogue_lineage("space://steps/other") is None


def test_broken_catalogue_fails_resolution_with_its_name(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool(tmp_path, cat)
    (cat / "catalogue.yaml").unlink()
    _use(_base(tmp_path, "s"), pool)
    with pytest.raises(ValueError, match="'acme'"):
        _resolve("space://steps/s")


def test_released_git_catalogue_resolves_through_space_uri(tmp_path):
    released = release_catalogue(tmp_path)
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(name="ci", public_key_file=str(released.public_key))
        ],
        catalogue_record_sources=[released.record_sources()],
    )
    pool = CataloguePool(
        parse_catalogue_entries([released.entry("acme-eval")]),
        CatalogueResolver(settings),
    )
    _use(_base(tmp_path), pool)
    path = _resolve("space://steps/eval/toy-accuracy")
    assert path.name == "bash" and (path / "step.yaml").is_file()
    assert str(tmp_path / "store") in str(path)
    lineage = SpaceURI.catalogue_lineage("space://steps/eval/toy-accuracy")
    assert lineage == {
        "catalogue": "acme-eval",
        "uri": released.uri,
        "access": "public",
        "version": released.version,
        "commit": released.commit,
        "step": "eval/toy-accuracy",
        "major": 1,
        "content_hash": lineage["content_hash"],
        "signer": "ci",
        "verification": "verified",
        "record_source": f"git {released.records_uri}",
        "location": released.uri,
        "approval": "not-required",
        "approver": "",
        "approval_source": "",
        "channel": "git",
        "digest": "",
        "pinned_by": "space",
    }


def test_entries_are_validated():
    with pytest.raises(CatalogueError, match="pin both version and commit"):
        parse_catalogue_entries([{"name": "a", "uri": "git+https://h/r"}])
    with pytest.raises(CatalogueError, match="taken"):
        parse_catalogue_entries(
            [{"name": "a", "uri": "file:///x"}, {"name": "a", "uri": "file:///y"}]
        )
    with pytest.raises(CatalogueError, match="commit"):
        parse_catalogue_entries(
            [
                {
                    "name": "a",
                    "uri": "git+https://h/r",
                    "version": "1.0.0",
                    "commit": "abc",
                }
            ]
        )
    assert parse_catalogue_entries(None) == []
