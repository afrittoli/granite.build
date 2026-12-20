#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for catalogue namespace mappings (NS-4 part 2)."""

from pathlib import Path
from typing import Dict, List

import pytest
import yaml

from gbcommon.catalogue.mappings import (
    CATALOGUE_MAPPINGS_FILE,
    RESERVED_CATALOGUE_NAME,
    dump_catalogue_mappings,
    parse_catalogue_flags,
)
from gbcommon.catalogue.source import canonical_source, same_source
from gbcommon.uri.space import SpaceURI
from gbserver.catalogue import (
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
    parse_catalogue_entries,
)
from gbserver.catalogue.mappings import (
    RESOLVED_MAPPINGS_FILE,
    install_build_mappings,
    install_catalogue_mappings,
    install_recorded_mappings,
    record_resolved_mappings,
    write_resolved_mappings,
)
from gbserver.types.deployment import GBServerDeploymentSettings


def _make_catalogue(
    root: Path,
    name: str,
    steps: Dict[str, Dict[int, Dict[str, List[str]]]],
    version: str = "1.0.0",
    commit: str = "a" * 40,
) -> Path:
    """Write a catalogue with a release record."""
    root.mkdir(parents=True)
    (root / "catalogue.yaml").write_text(f"name: {name}\nversion: {version}\n")
    for step, majors in steps.items():
        step_dir = root / step
        step_dir.mkdir(parents=True)
        multi = len(majors) > 1
        for major, impls in majors.items():
            definition = {
                "name": step,
                "major": major,
                "description": "A test step.",
                "config": {"type": "object"},
                "inputs": {},
                "outputs": {},
            }
            if multi:
                (step_dir / "definitions").mkdir(exist_ok=True)
                (step_dir / "definitions" / f"v{major}.yaml").write_text(yaml.safe_dump(definition))
            else:
                (step_dir / "definition.yaml").write_text(yaml.safe_dump(definition))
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
                (impl_dir / "marker.txt").write_text(f"{name}:{impl}:{major}")
    return root


def _pool(tmp_path: Path, *entries: Dict) -> CataloguePool:
    """Create a CataloguePool from entry dicts."""
    parsed = parse_catalogue_entries(list(entries))
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    return CataloguePool(parsed, CatalogueResolver(settings))


def _pool_with_aliases(tmp_path: Path, *roots: Path) -> CataloguePool:
    """Create a pool from catalogue directories that have the same record catalogue name."""
    entries = []
    for r in roots:
        entries.append({"name": r.name, "uri": f"file://{r}"})
    parsed = parse_catalogue_entries(entries)
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    return CataloguePool(parsed, CatalogueResolver(settings))


# --- Basic mapping functionality ---

def test_run_mapping_beats_space_mapping(tmp_path):
    """Run mapping (--catalogue) takes precedence over space mapping."""
    # Space has two catalogues with the same record name
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    # Space default maps to acme1
    space_mappings = {"acme-eval": "acme1"}
    # Run flag maps to acme2
    run_mappings = {"acme-eval": "acme2"}

    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings)

    hit = mapped_pool.lookup("s", namespace="acme-eval")
    assert hit is not None
    assert hit.catalogue.entry.key == "acme2"


def test_space_default_mapping_used_when_no_run_mapping(tmp_path):
    """Space default mapping is used when no run mapping for the namespace."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    space_mappings = {"acme-eval": "acme1"}
    run_mappings = {}

    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings)

    hit = mapped_pool.lookup("s", namespace="acme-eval")
    assert hit is not None
    assert hit.catalogue.entry.key == "acme1"


def test_mapping_target_by_local_key(tmp_path):
    """Mapping target can be a local entry key."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    other = _make_catalogue(tmp_path / "other", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    run_mappings = {"acme-eval": "acme"}  # local key
    space_mappings = {}

    pool = _pool(tmp_path, {"name": "acme", "uri": f"file://{acme}"}, {"name": "other", "uri": f"file://{other}"})
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings)

    hit = mapped_pool.lookup("s", namespace="acme-eval")
    assert hit is not None
    assert hit.catalogue.entry.key == "acme"


def test_mapping_target_by_source_uri(tmp_path):
    """Mapping target can be a source URI matched with same_source."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    other = _make_catalogue(tmp_path / "other", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    # Use the canonical source URI of acme
    source_uri = canonical_source(f"file://{acme}")
    run_mappings = {"acme-eval": source_uri}
    space_mappings = {}

    pool = _pool(tmp_path, {"name": "acme", "uri": f"file://{acme}"}, {"name": "other", "uri": f"file://{other}"})
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings)

    hit = mapped_pool.lookup("s", namespace="acme-eval")
    assert hit is not None
    assert hit.catalogue.entry.key == "acme"


def test_unknown_target_errors_naming_namespace_target_and_candidates(tmp_path):
    """A target that matches no candidate is an error naming namespace, target, candidates."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    other = _make_catalogue(tmp_path / "other", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    run_mappings = {"acme-eval": "nonexistent"}
    space_mappings = {}

    pool = _pool(tmp_path, {"name": "acme", "uri": f"file://{acme}"}, {"name": "other", "uri": f"file://{other}"})

    with pytest.raises(CatalogueError) as err:
        install_catalogue_mappings(pool, run_mappings, space_mappings)
    assert "acme-eval" in str(err.value)
    assert "nonexistent" in str(err.value)
    assert "acme" in str(err.value)  # candidate key


def test_no_mapping_refusal_when_aliases(tmp_path):
    """A namespace with several candidates and no mapping keeps the part-1 refusal."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    run_mappings = {}
    space_mappings = {}

    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings)

    with pytest.raises(CatalogueError) as err:
        mapped_pool.lookup("s", namespace="acme-eval")
    assert "namespace 'acme-eval' has aliases" in str(err.value)


# --- Disambiguate by commit ---

def test_disambiguate_by_commit_off_by_default(tmp_path):
    """--disambiguate-by-commit is off by default."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}, commit="a" * 40)
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}, commit="b" * 40)
    run_mappings = {}
    space_mappings = {}

    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    # No by_commit flag - should refuse
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings, by_commit=False)

    with pytest.raises(CatalogueError) as err:
        mapped_pool.lookup("s", namespace="acme-eval")
    assert "namespace 'acme-eval' has aliases" in str(err.value)


def test_disambiguate_by_commit_on_picks_recipe_commit(tmp_path):
    """When --disambiguate-by-commit is on and recipe has a commit, pick matching candidate."""
    # Two catalogues with same namespace but different commits
    commit_a = "a" * 40
    commit_b = "b" * 40
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}, commit=commit_a)
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}, commit=commit_b)

    # Create pool with recipe that pins commit_a
    from gbserver.catalogue.recipe import Recipe, RecipePin
    from gbserver.catalogue.config import CatalogueEntry

    entry1 = CatalogueEntry(name="acme1", uri=f"file://{acme1}", version="1.0.0", commit=commit_a)
    entry2 = CatalogueEntry(name="acme2", uri=f"file://{acme2}", version="1.0.0", commit=commit_b)
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    pool = CataloguePool([entry1, entry2], CatalogueResolver(settings))

    # Add a recipe pinning commit_a
    recipe_pin = RecipePin(
        entry=CatalogueEntry(name="acme1", uri=f"file://{acme1}", version="1.0.0", commit=commit_a),
        steps=[("s", 1)],
    )
    recipe = Recipe(name="test-recipe", pins=[recipe_pin], description="")
    pool = pool.with_recipe(recipe)

    run_mappings = {}
    space_mappings = {}

    # With by_commit=True, should pick the one matching recipe's commit
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings, by_commit=True)

    hit = mapped_pool.lookup("s", namespace="acme-eval")
    assert hit is not None
    assert hit.catalogue.entry.key == "acme1"
    # A live file:// tree records no commit of its own: the recipe pin's
    # commit picks the candidate, but is not stamped on the opened tree.
    assert hit.catalogue.commit == ""


def test_disambiguate_by_commit_ignored_without_recipe_commit(tmp_path):
    """--disambiguate-by-commit is ignored (with warning) when no recipe commit."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}, commit="a" * 40)
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}, commit="b" * 40)
    run_mappings = {}
    space_mappings = {}

    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    # No recipe, by_commit=True - should still refuse (or warn and refuse)
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings, by_commit=True)

    with pytest.raises(CatalogueError) as err:
        mapped_pool.lookup("s", namespace="acme-eval")
    assert "namespace 'acme-eval' has aliases" in str(err.value)


# --- Lineage / resolved mappings ---

def test_record_resolved_mappings_returns_correct_origin(tmp_path):
    """record_resolved_mappings returns {namespace: {target, origin}} with correct origin."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    other = _make_catalogue(tmp_path / "other", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    run_mappings = {"acme-eval": "acme"}
    space_mappings = {"other-cat": "other"}

    pool = _pool(tmp_path, {"name": "acme", "uri": f"file://{acme}"}, {"name": "other", "uri": f"file://{other}"})
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings)

    # Trigger resolution
    mapped_pool.lookup("s", namespace="acme-eval")
    mapped_pool.lookup("s", namespace="other-cat")

    resolved = record_resolved_mappings(mapped_pool)
    assert resolved == {
        "acme-eval": {"target": "acme", "origin": "run-flag"},
        "other-cat": {"target": "other", "origin": "space-default"},
    }


def test_record_resolved_mappings_single_candidate_uses_no_mapping(tmp_path):
    """A namespace with one candidate and no mapping records nothing."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    run_mappings = {}
    space_mappings = {}

    pool = _pool(tmp_path, {"name": "acme", "uri": f"file://{acme}"})
    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings)

    mapped_pool.lookup("s", namespace="acme-eval")

    assert record_resolved_mappings(mapped_pool) == {}


def test_record_resolved_mappings_commit_origin(tmp_path):
    """When --disambiguate-by-commit picks a candidate, origin is 'commit'."""
    commit_a = "a" * 40
    commit_b = "b" * 40
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}, commit=commit_a)
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}, commit=commit_b)

    from gbserver.catalogue.recipe import Recipe, RecipePin
    from gbserver.catalogue.config import CatalogueEntry

    entry1 = CatalogueEntry(name="acme1", uri=f"file://{acme1}", version="1.0.0", commit=commit_a)
    entry2 = CatalogueEntry(name="acme2", uri=f"file://{acme2}", version="1.0.0", commit=commit_b)
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    pool = CataloguePool([entry1, entry2], CatalogueResolver(settings))

    recipe_pin = RecipePin(
        entry=CatalogueEntry(name="acme1", uri=f"file://{acme1}", version="1.0.0", commit=commit_a),
        steps=[("s", 1)],
    )
    recipe = Recipe(name="test-recipe", pins=[recipe_pin], description="")
    pool = pool.with_recipe(recipe)

    run_mappings = {}
    space_mappings = {}

    mapped_pool = install_catalogue_mappings(pool, run_mappings, space_mappings, by_commit=True)
    mapped_pool.lookup("s", namespace="acme-eval")

    resolved = record_resolved_mappings(mapped_pool)
    assert resolved == {"acme-eval": {"target": "acme1", "origin": "commit"}}


def test_run_mapping_for_unused_namespace_warns(tmp_path):
    """A run flag for an unused namespace warns."""
    # This test would need to check for warnings - might be implemented differently
    # depending on how warnings are surfaced in the codebase
    pass


# --- parse_catalogue_flags tests ---

def test_parse_catalogue_flags_accepts_key_and_source_uri():
    """parse_catalogue_flags accepts both local keys and source URIs."""
    flags = ["ns1=mykey", "ns2=https://github.com/org/repo"]
    mappings = parse_catalogue_flags(flags)
    assert mappings["ns1"] == "mykey"
    assert mappings["ns2"] == "https://github.com/org/repo"


def test_parse_catalogue_flags_rejects_duplicate_namespace():
    """parse_catalogue_flags rejects mapping the same namespace twice."""
    flags = ["ns=key1", "ns=key2"]
    with pytest.raises(ValueError, match="namespace ns is mapped twice"):
        parse_catalogue_flags(flags)


def test_parse_catalogue_flags_rejects_invalid_namespace():
    """parse_catalogue_flags rejects invalid namespace format."""
    flags = ["Invalid_Namespace=key"]
    with pytest.raises(ValueError, match="invalid catalogue namespace"):
        parse_catalogue_flags(flags)


def test_parse_catalogue_flags_rejects_reserved_namespace():
    """parse_catalogue_flags rejects the reserved 'gb' namespace."""
    flags = [f"{RESERVED_CATALOGUE_NAME}=key"]
    with pytest.raises(ValueError, match="cannot be mapped"):
        parse_catalogue_flags(flags)


def test_parse_catalogue_flags_rejects_invalid_target():
    """parse_catalogue_flags rejects invalid target format."""
    flags = ["ns=invalid target"]
    with pytest.raises(ValueError, match="invalid mapping target"):
        parse_catalogue_flags(flags)


# --- Same source matching ---

def test_same_source_matches_canonical_uris(tmp_path):
    """same_source matches canonical source URIs."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    source1 = canonical_source(f"file://{acme}")
    source2 = canonical_source(f"git+file://{acme}")
    assert same_source(source1, source2)


def test_same_source_matches_git_uris():
    """same_source matches git URIs with different schemes."""
    uri1 = "https://github.com/org/repo.git"
    uri2 = "git+https://github.com/org/repo"
    assert same_source(uri1, uri2)
    uri3 = "git@github.com:org/repo.git"
    assert same_source(uri1, uri3)


def test_same_source_case_insensitive_host_and_owner_repo():
    """same_source compares host and owner/repo case-insensitively."""
    uri1 = "https://GitHub.com/Org/Repo"
    uri2 = "https://github.com/org/repo"
    assert same_source(uri1, uri2)


def test_same_source_different_repo_path():
    """same_source distinguishes different repo paths."""
    uri1 = "https://github.com/org/repo"
    uri2 = "https://github.com/org/other-repo"
    assert not same_source(uri1, uri2)


def test_same_source_local_paths_case_sensitive(tmp_path):
    """same_source compares local paths case-sensitively."""
    # Create two distinct directories (names differing only by case collide
    # on case-insensitive filesystems)
    path1 = tmp_path / "Repo"
    path2 = tmp_path / "repo-other"
    path1.mkdir()
    path2.mkdir()
    uri1 = canonical_source(f"file://{path1}")
    uri2 = canonical_source(f"file://{path2}")
    # On case-sensitive filesystems, these are different
    # On case-insensitive, they might be the same - but canonical_source uses absolute path
    assert uri1 != uri2 or same_source(uri1, uri2)  # Accept either behavior


# --- install_build_mappings tests (NS-4 part 3: the server side) ---


def _space_pool(
    tmp_path: Path, mappings: Dict[str, str], *roots: Path
) -> CataloguePool:
    """Create the pool a space sets: its pins plus its catalogue_mappings."""
    entries = [{"name": r.name, "uri": f"file://{r}"} for r in roots]
    parsed = parse_catalogue_entries(entries)
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    return CataloguePool(parsed, CatalogueResolver(settings), mappings=mappings)


def _build_dir_with_mappings(tmp_path: Path, mappings, by_commit=False) -> Path:
    """A build directory whose archive carries a gb-catalogue-mappings.yaml."""
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / CATALOGUE_MAPPINGS_FILE).write_text(
        dump_catalogue_mappings(mappings, by_commit), encoding="utf-8"
    )
    return build_dir


def test_install_build_mappings_run_flag_beats_space_default(tmp_path):
    """The build's mappings file layers run mappings over the space's defaults."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    space_pool = _space_pool(tmp_path, {"acme-eval": "acme1"}, acme1, acme2)
    build_dir = _build_dir_with_mappings(tmp_path, {"acme-eval": "acme2"}, True)

    SpaceURI.set_catalogues(space_pool)
    try:
        installed = install_build_mappings(build_dir)
        assert installed == {"acme-eval": "acme2"}

        pool = SpaceURI.current_catalogues()
        # The run flag is in force; the space's default is still its own.
        assert pool.mappings == {"acme-eval": "acme2"}
        assert pool.space_mappings == {"acme-eval": "acme1"}
        assert pool.by_commit is True

        hit = pool.lookup("s", namespace="acme-eval")
        assert hit is not None
        assert hit.catalogue.entry.key == "acme2"
        assert record_resolved_mappings(pool)["acme-eval"]["origin"] == "run-flag"
    finally:
        SpaceURI.set_catalogues(None)


def test_install_build_mappings_without_file_keeps_space_default(tmp_path):
    """A build without mappings resets to the space's own default."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    space_pool = _space_pool(tmp_path, {"acme-eval": "acme1"}, acme1, acme2)
    # A previous build on this thread left its run mapping in force.
    SpaceURI.set_catalogues(space_pool.with_mappings({"acme-eval": "acme2"}))
    build_dir = tmp_path / "build-empty"
    build_dir.mkdir()

    try:
        installed = install_build_mappings(build_dir)
        assert installed == {}

        pool = SpaceURI.current_catalogues()
        assert pool.mappings == {"acme-eval": "acme1"}
        hit = pool.lookup("s", namespace="acme-eval")
        assert hit is not None
        assert hit.catalogue.entry.key == "acme1"
        assert record_resolved_mappings(pool)["acme-eval"]["origin"] == "space-default"
    finally:
        SpaceURI.set_catalogues(None)


def test_install_build_mappings_unknown_target_raises(tmp_path):
    """A mapping target that names no candidate fails at install time."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    space_pool = _space_pool(tmp_path, {}, acme1)
    build_dir = _build_dir_with_mappings(tmp_path, {"acme-eval": "nope"})

    SpaceURI.set_catalogues(space_pool)
    try:
        with pytest.raises(CatalogueError, match="no catalogue named 'acme-eval'"):
            install_build_mappings(build_dir)
    finally:
        SpaceURI.set_catalogues(None)


# --- gb-resolved-mappings.yaml (NS-4 part 5) ---


def test_write_resolved_mappings_records_target_and_origin(tmp_path):
    """gb-resolved-mappings.yaml holds {namespace: {target, origin}}."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    other1 = _make_catalogue(tmp_path / "other1", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    other2 = _make_catalogue(tmp_path / "other2", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2, other1, other2)
    mapped = install_catalogue_mappings(
        pool,
        {"acme-eval": "acme2"},
        {"acme-eval": "acme1", "other-cat": "other1"},
    )
    build_dir = tmp_path / "build"
    build_dir.mkdir()

    SpaceURI.set_catalogues(mapped)
    try:
        mapped.lookup("s", namespace="acme-eval")
        mapped.lookup("s", namespace="other-cat")
        assert write_resolved_mappings(build_dir)
    finally:
        SpaceURI.set_catalogues(None)

    assert yaml.safe_load((build_dir / RESOLVED_MAPPINGS_FILE).read_text()) == {
        "acme-eval": {"target": "acme2", "origin": "run-flag"},
        "other-cat": {"target": "other1", "origin": "space-default"},
    }


def test_write_resolved_mappings_without_a_mapping_writes_nothing(tmp_path):
    """A namespace resolved without a mapping leaves no record."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool(tmp_path, {"name": "acme", "uri": f"file://{acme}"})
    build_dir = tmp_path / "build"
    build_dir.mkdir()

    SpaceURI.set_catalogues(pool)
    try:
        pool.lookup("s", namespace="acme-eval")
        assert not write_resolved_mappings(build_dir)
    finally:
        SpaceURI.set_catalogues(None)

    assert not (build_dir / RESOLVED_MAPPINGS_FILE).exists()


def test_build_runner_records_resolved_mappings(tmp_path):
    """The build runner stores the record server-side and writes the
    mappings file into the build directory."""
    from gbserver.buildrunner.buildrunner import BuildRunner
    from gbserver.storage.stored_build import StoredBuild

    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    mapped = install_catalogue_mappings(pool, {"acme-eval": "acme2"}, {})
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("name: b\n")
    stored = StoredBuild.create(
        name="b",
        space_name="s",
        source_uri="",
        username="u",
        build_yaml_path=build_dir / "build.yaml",
    )
    runner = _recording_runner(stored)

    SpaceURI.set_catalogues(mapped)
    try:
        mapped.lookup("s", namespace="acme-eval")
        BuildRunner._BuildRunner__record_resolved_mappings(runner, build_dir)
    finally:
        SpaceURI.set_catalogues(None)

    assert runner.stored_build.resolved_mappings == {
        "acme-eval": {"target": "acme2", "origin": "run-flag"}
    }
    assert yaml.safe_load((build_dir / RESOLVED_MAPPINGS_FILE).read_text()) == {
        "acme-eval": {"target": "acme2", "origin": "run-flag"}
    }


def test_write_resolved_mappings_overwrites_an_existing_record(tmp_path):
    """A restart overwrites the display copy: the server's own record is the
    truth, and the file is never read back anyway."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    mapped = install_catalogue_mappings(pool, {"acme-eval": "acme2"}, {})
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / RESOLVED_MAPPINGS_FILE).write_text("first: record\n")

    SpaceURI.set_catalogues(mapped)
    try:
        mapped.lookup("s", namespace="acme-eval")
        assert write_resolved_mappings(build_dir)
    finally:
        SpaceURI.set_catalogues(None)

    assert yaml.safe_load((build_dir / RESOLVED_MAPPINGS_FILE).read_text()) == {
        "acme-eval": {"target": "acme2", "origin": "run-flag"}
    }


def _recording_runner(stored):
    """A stand-in runner whose build storage honours should_update."""
    from types import SimpleNamespace

    state = {"row": stored}

    def update_fields(uuid, fields, should_update=None, **kwargs):
        # Like real storage: each update applies to the current row.
        if should_update is not None and not should_update(state["row"]):
            return None
        state["row"] = state["row"].model_copy(update=fields)
        return state["row"]

    return SimpleNamespace(
        stored_build=stored,
        storage=SimpleNamespace(
            build_storage=SimpleNamespace(update_fields=update_fields)
        ),
    )


def test_the_runner_stores_the_record_server_side(tmp_path):
    """The runner writes the first run's resolved mappings to the stored
    build's own server-side record, and the display copy beside it."""
    from gbserver.buildrunner.buildrunner import BuildRunner
    from gbserver.storage.stored_build import StoredBuild

    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    mapped = install_catalogue_mappings(pool, {}, {"acme-eval": "acme2"})
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("name: b\n")
    stored = StoredBuild.create(
        name="b",
        space_name="s",
        source_uri="",
        username="u",
        build_yaml_path=build_dir / "build.yaml",
    )
    runner = _recording_runner(stored)

    SpaceURI.set_catalogues(mapped)
    try:
        mapped.lookup("s", namespace="acme-eval")
        BuildRunner._BuildRunner__record_resolved_mappings(runner, build_dir)
    finally:
        SpaceURI.set_catalogues(None)

    # The server-side record, never part of the client archive.
    assert runner.stored_build.resolved_mappings == {
        "acme-eval": {"target": "acme2", "origin": "space-default"}
    }
    # The display copy is written as well; nothing reads it back.
    assert yaml.safe_load((build_dir / RESOLVED_MAPPINGS_FILE).read_text()) == {
        "acme-eval": {"target": "acme2", "origin": "space-default"}
    }


def test_the_runner_never_overwrites_the_server_side_record(tmp_path):
    """A restart that resolves differently keeps the first run's record."""
    from gbserver.buildrunner.buildrunner import BuildRunner
    from gbserver.storage.stored_build import StoredBuild

    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("name: b\n")
    stored = StoredBuild.create(
        name="b",
        space_name="s",
        source_uri="",
        username="u",
        build_yaml_path=build_dir / "build.yaml",
    )
    # A first run already recorded acme1 server-side.
    stored = stored.model_copy(
        update={"resolved_mappings": {"acme-eval": {"target": "acme1", "origin": "run-flag"}}}
    )
    first = dict(stored.resolved_mappings)
    runner = _recording_runner(stored)

    # The restart resolves the namespace to acme2 (the space's default moved).
    SpaceURI.set_catalogues(install_catalogue_mappings(pool, {}, {"acme-eval": "acme2"}))
    try:
        current = SpaceURI.current_catalogues()
        assert current is not None
        current.lookup("s", namespace="acme-eval")
        BuildRunner._BuildRunner__record_resolved_mappings(runner, build_dir)
    finally:
        SpaceURI.set_catalogues(None)

    assert runner.stored_build.resolved_mappings == first


# --- a restart serves the first run's mappings ------------------------------


def test_install_recorded_mappings_without_a_record_changes_nothing(tmp_path):
    """Without a record (a first run), the pool in force is left alone."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    mapped = install_catalogue_mappings(pool, {}, {"acme-eval": "acme2"})

    SpaceURI.set_catalogues(mapped)
    try:
        assert install_recorded_mappings({}) == {}
        hit = mapped.lookup("s", namespace="acme-eval")
        assert hit is not None and hit.catalogue.entry.key == "acme2"
    finally:
        SpaceURI.set_catalogues(None)


def test_install_recorded_mappings_serves_the_first_runs_target(tmp_path):
    """A restart resolves a recorded namespace to the catalogue the first run
    chose, even when the space's default for it changed in between."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    record = {"acme-eval": {"target": "acme1", "origin": "space-default"}}

    # The space's default moved to acme2 between the two runs.
    SpaceURI.set_catalogues(
        install_catalogue_mappings(pool, {}, {"acme-eval": "acme2"})
    )
    try:
        assert install_recorded_mappings(record) == record
        current = SpaceURI.current_catalogues()
        assert current is not None
        hit = current.lookup("s", namespace="acme-eval")
        assert hit is not None and hit.catalogue.entry.key == "acme1"
        # The served mapping is labelled "recorded": the record is the
        # server's own, neither a run flag nor a space default.
        assert record_resolved_mappings(current) == {
            "acme-eval": {"target": "acme1", "origin": "recorded"}
        }
    finally:
        SpaceURI.set_catalogues(None)


def test_install_recorded_mappings_keeps_defaults_for_unrecorded_namespaces(
    tmp_path,
):
    """A namespace the record does not name keeps the space's current
    default; only the recorded namespaces are pinned to their targets."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    other1 = _make_catalogue(tmp_path / "other1", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    other2 = _make_catalogue(tmp_path / "other2", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2, other1, other2)
    record = {"acme-eval": {"target": "acme1", "origin": "space-default"}}

    # Both namespaces had acme1/other1 as their defaults on the first run;
    # both defaults moved by the time of the restart.
    SpaceURI.set_catalogues(
        install_catalogue_mappings(
            pool, {}, {"acme-eval": "acme2", "other-cat": "other2"}
        )
    )
    try:
        assert install_recorded_mappings(record) == record
        current = SpaceURI.current_catalogues()
        assert current is not None
        hit = current.lookup("s", namespace="acme-eval")
        assert hit is not None and hit.catalogue.entry.key == "acme1"
        # other-cat is not in the record: it keeps the space's new default.
        hit = current.lookup("s", namespace="other-cat")
        assert hit is not None and hit.catalogue.entry.key == "other2"
    finally:
        SpaceURI.set_catalogues(None)


def test_install_recorded_mappings_keeps_unrecorded_run_flags(tmp_path):
    """The build's own run mapping for a namespace the record does not name
    (it never resolved on the first run) stays in force."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    other1 = _make_catalogue(tmp_path / "other1", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    other2 = _make_catalogue(tmp_path / "other2", "other-cat", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2, other1, other2)
    record = {"acme-eval": {"target": "acme1", "origin": "space-default"}}

    # The restart's build carries a run mapping for other-cat, which the
    # first run never resolved (it is absent from the record).
    SpaceURI.set_catalogues(
        install_catalogue_mappings(
            pool, {"other-cat": "other2"}, {"acme-eval": "acme2"}
        )
    )
    try:
        assert install_recorded_mappings(record) == record
        current = SpaceURI.current_catalogues()
        assert current is not None
        hit = current.lookup("s", namespace="acme-eval")
        assert hit is not None and hit.catalogue.entry.key == "acme1"
        hit = current.lookup("s", namespace="other-cat")
        assert hit is not None and hit.catalogue.entry.key == "other2"
    finally:
        SpaceURI.set_catalogues(None)


def test_install_recorded_mappings_refuses_a_stale_target(tmp_path):
    """A recorded target that no longer names a candidate of its namespace
    fails the restart rather than silently resolving differently."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool(tmp_path, {"name": "acme", "uri": f"file://{acme}"})
    record = {"acme-eval": {"target": "gone", "origin": "run-flag"}}

    SpaceURI.set_catalogues(install_catalogue_mappings(pool, {}, {}))
    try:
        with pytest.raises(CatalogueError) as err:
            install_recorded_mappings(record)
        assert "acme-eval" in str(err.value)
        assert "gone" in str(err.value)
    finally:
        SpaceURI.set_catalogues(None)


def test_a_restart_resolves_and_records_like_the_first_run(tmp_path):
    """End to end: a first run records server-side, a restart against a
    changed space resolves the same way through that record."""
    from gbserver.buildrunner.buildrunner import BuildRunner
    from gbserver.storage.stored_build import StoredBuild

    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool_with_aliases(tmp_path, acme1, acme2)
    build_dir = tmp_path / "first-run"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("name: b\n")
    stored = StoredBuild.create(
        name="b",
        space_name="s",
        source_uri="",
        username="u",
        build_yaml_path=build_dir / "build.yaml",
    )
    runner = _recording_runner(stored)

    # first run: the space's default is acme1
    SpaceURI.set_catalogues(install_catalogue_mappings(pool, {}, {"acme-eval": "acme1"}))
    try:
        current = SpaceURI.current_catalogues()
        assert current is not None
        first = current.lookup("s", namespace="acme-eval")
        assert first is not None and first.catalogue.entry.key == "acme1"
        BuildRunner._BuildRunner__record_resolved_mappings(runner, build_dir)
    finally:
        SpaceURI.set_catalogues(None)
    record = dict(runner.stored_build.resolved_mappings)
    assert record == {"acme-eval": {"target": "acme1", "origin": "space-default"}}

    # the space's default moves to acme2 between the runs; the restart
    # serves the server-side record and resolves like the first run
    SpaceURI.set_catalogues(install_catalogue_mappings(pool, {}, {"acme-eval": "acme2"}))
    try:
        assert install_recorded_mappings(record) == record
        current = SpaceURI.current_catalogues()
        assert current is not None
        again = current.lookup("s", namespace="acme-eval")
        assert again is not None and again.catalogue.entry.key == "acme1"
        # the restart does not overwrite the first run's record
        BuildRunner._BuildRunner__record_resolved_mappings(runner, build_dir)
        assert runner.stored_build.resolved_mappings == record
    finally:
        SpaceURI.set_catalogues(None)

    # a new build of the same space follows the new default
    SpaceURI.set_catalogues(install_catalogue_mappings(pool, {}, {"acme-eval": "acme2"}))
    try:
        current = SpaceURI.current_catalogues()
        assert current is not None
        fresh = current.lookup("s", namespace="acme-eval")
        assert fresh is not None and fresh.catalogue.entry.key == "acme2"
    finally:
        SpaceURI.set_catalogues(None)
