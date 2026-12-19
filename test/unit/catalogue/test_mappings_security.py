#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Security behaviour of catalogue namespace mappings (NS-4 review fixes).

A mapping only chooses among the space's verified catalogues: the
``--disambiguate-by-commit`` pick must not choose a catalogue the recipe pin
does not name, a mapping must not choose one that only verified under policy
``warn``, a locked space refuses a build's overriding ``--catalogue`` flag,
and the server's own resolved-mappings record is the truth, over anything a
client put in the build archive.
"""

from pathlib import Path

import pytest
import yaml
from libgbtest.catalogue import release_catalogue

from gbcommon.catalogue.source import canonical_source
from gbcommon.uri.space import SpaceURI
from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
)
from gbserver.catalogue.mappings import (
    RESOLVED_MAPPINGS_FILE,
    install_catalogue_mappings,
    record_resolved_mappings,
    write_resolved_mappings,
)
from gbserver.catalogue.recipe import Recipe, RecipePin
from gbserver.types.deployment import (
    CatalogueSignerConfig,
    GBServerDeploymentSettings,
)


def _make_catalogue(root: Path, name: str) -> Path:
    """A live ``file://`` catalogue whose catalogue.yaml names it ``name``."""
    root.mkdir(parents=True)
    (root / "catalogue.yaml").write_text(f"name: {name}\nversion: 1.0.0\n")
    step = root / "s"
    step.mkdir()
    (step / "definition.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "s",
                "major": 1,
                "description": "A test step.",
                "config": {"type": "object"},
                "inputs": {},
                "outputs": {},
            }
        )
    )
    impl = step / "bash"
    impl.mkdir()
    (impl / "step.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "s",
                "version": "v1",
                "type": "custom",
                "implements": "s@1",
                "environment_configs": {"Bash": {}},
            }
        )
    )
    return root


def _entry(
    name: str,
    root: Path,
    version: str = "",
    commit: str = "",
    source: str = "",
) -> CatalogueEntry:
    """A space pin of the live catalogue at ``root``, keyed ``name``."""
    return CatalogueEntry(
        name=name,
        uri=f"file://{root}",
        version=version,
        commit=commit,
        source=source,
    )


def _pool(tmp_path: Path, *entries: CatalogueEntry) -> CataloguePool:
    """A pool of the given entries on a development server."""
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    return CataloguePool(list(entries), CatalogueResolver(settings))


def _two_aliases(tmp_path: Path):
    """Two live catalogues whose records both name the namespace ``acme-eval``."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval")
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval")
    return acme1, acme2


# --- --disambiguate-by-commit picks only what the recipe pin names ---------


def test_by_commit_requires_the_recipe_pins_identity_uri(tmp_path):
    """A pin whose commit matches one candidate but whose uri names another
    picks nothing: the commit alone must not choose a catalogue."""
    commit_a = "a" * 40
    commit_b = "b" * 40
    acme1, acme2 = _two_aliases(tmp_path)
    pool = _pool(
        tmp_path,
        _entry("acme1", acme1, version="1.0.0", commit=commit_a),
        _entry("acme2", acme2, version="1.0.0", commit=commit_b),
    )
    # The recipe pins acme2's uri at acme1's commit.
    pin = RecipePin(
        entry=_entry("acme2", acme2, commit=commit_a),
        steps=[("s", 1)],
    )
    pool = pool.with_recipe(Recipe(name="r", pins=[pin], description=""))

    mapped = install_catalogue_mappings(pool, {}, {}, by_commit=True)
    with pytest.raises(CatalogueError) as err:
        mapped.lookup("s", namespace="acme-eval")
    assert "has aliases" in str(err.value)


def test_by_commit_refuses_a_bare_commit_candidate(tmp_path):
    """A candidate pinned by commit alone (no version, unverified) is never
    picked by the commit disambiguation, even on a matching commit."""
    commit_a = "a" * 40
    acme1, acme2 = _two_aliases(tmp_path)
    pool = _pool(
        tmp_path,
        _entry("acme1", acme1, version="1.0.0", commit="b" * 40),
        _entry("acme2", acme2, commit=commit_a),
    )
    pin = RecipePin(
        entry=_entry("acme2", acme2, version="1.0.0", commit=commit_a),
        steps=[("s", 1)],
    )
    pool = pool.with_recipe(Recipe(name="r", pins=[pin], description=""))

    mapped = install_catalogue_mappings(pool, {}, {}, by_commit=True)
    with pytest.raises(CatalogueError) as err:
        mapped.lookup("s", namespace="acme-eval")
    assert "has aliases" in str(err.value)


def test_by_commit_refuses_ambiguous_matches(tmp_path):
    """Two candidates the recipe pin matches equally are an error, not a pick."""
    commit_a = "a" * 40
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval")
    # Two pins of the same tree: same uri, version and commit, different keys.
    pool = _pool(
        tmp_path,
        _entry("acme1", acme1, version="1.0.0", commit=commit_a),
        _entry("acme1-copy", acme1, version="1.0.0", commit=commit_a),
    )
    pin = RecipePin(
        entry=_entry("acme1", acme1, version="1.0.0", commit=commit_a),
        steps=[("s", 1)],
    )
    pool = pool.with_recipe(Recipe(name="r", pins=[pin], description=""))

    mapped = install_catalogue_mappings(pool, {}, {}, by_commit=True)
    with pytest.raises(CatalogueError) as err:
        mapped.lookup("s", namespace="acme-eval")
    assert "matches several catalogues" in str(err.value)


# --- a mapping chooses only a verified catalogue ---------------------------


def test_mapping_to_a_catalogue_with_verification_errors_is_refused(tmp_path):
    """A mapping may not choose a catalogue that only verified under warn."""
    good = release_catalogue(tmp_path, key_stem="good")
    bad = release_catalogue(tmp_path, sign=False, key_stem="bad")
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_policy="warn",
        catalogue_trusted_signers=[
            CatalogueSignerConfig(name="ci", public_key_file=str(good.public_key))
        ],
        catalogue_record_sources=[good.record_sources(), bad.record_sources()],
    )
    pool = CataloguePool(
        [CatalogueEntry(**good.entry("good")), CatalogueEntry(**bad.entry("bad"))],
        CatalogueResolver(settings),
    )

    # Refused when the build's mappings are installed...
    with pytest.raises(CatalogueError) as err:
        install_catalogue_mappings(pool, {"acme-eval": "bad"}, {})
    assert "only accepted under policy warn" in str(err.value)
    # ... and again when a mapping already in force resolves the namespace.
    mapped = pool.with_mappings({"acme-eval": "bad"})
    with pytest.raises(CatalogueError) as err:
        mapped.lookup("eval/toy-accuracy", namespace="acme-eval")
    assert "only accepted under policy warn" in str(err.value)


# --- locked spaces ---------------------------------------------------------


def test_locked_mappings_refuse_a_differing_run_mapping(tmp_path):
    """catalogue_mappings_locked refuses a --catalogue flag that overrides the
    space's saved default; one that repeats it is allowed."""
    acme1, acme2 = _two_aliases(tmp_path)
    pool = _pool(tmp_path, _entry("acme1", acme1), _entry("acme2", acme2))

    with pytest.raises(CatalogueError) as err:
        install_catalogue_mappings(
            pool, {"acme-eval": "acme2"}, {"acme-eval": "acme1"}, locked=True
        )
    assert "catalogue mappings are locked" in str(err.value)

    mapped = install_catalogue_mappings(
        pool, {"acme-eval": "acme1"}, {"acme-eval": "acme1"}, locked=True
    )
    hit = mapped.lookup("s", namespace="acme-eval")
    assert hit is not None and hit.catalogue.entry.key == "acme1"


# --- mapping origin --------------------------------------------------------


def test_run_mapping_origin_is_run_flag_even_when_equal_to_the_default(tmp_path):
    """A --catalogue flag is a run flag in the record and lineage even when it
    maps the namespace to the same catalogue the space's default does."""
    acme1, acme2 = _two_aliases(tmp_path)
    pool = _pool(tmp_path, _entry("acme1", acme1), _entry("acme2", acme2))

    mapped = install_catalogue_mappings(
        pool, {"acme-eval": "acme2"}, {"acme-eval": "acme2"}
    )
    hit = mapped.lookup("s", namespace="acme-eval")
    assert hit is not None and hit.catalogue.entry.key == "acme2"
    assert hit.lineage()["mapping"] == {"target": "acme2", "origin": "run-flag"}
    assert record_resolved_mappings(mapped) == {
        "acme-eval": {"target": "acme2", "origin": "run-flag"}
    }


# --- ambiguous mapping targets ---------------------------------------------


def test_a_target_matching_two_entries_raises(tmp_path):
    """A mapping target that names two candidates of the namespace is an
    error, not a silent pick of the first."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval")
    # Two pins of the same tree under different keys: the source uri names both.
    pool = _pool(tmp_path, _entry("acme1", acme1), _entry("acme1-copy", acme1))

    target = canonical_source(f"file://{acme1}")
    with pytest.raises(CatalogueError) as err:
        install_catalogue_mappings(pool, {"acme-eval": target}, {})
    assert "matches multiple catalogues" in str(err.value)


# --- stale space defaults --------------------------------------------------


def test_a_stale_space_default_does_not_fail_install(tmp_path):
    """A space default for a namespace no catalogue names is ignored, not an
    error: the build still resolves the namespaces that do exist."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval")
    pool = _pool(tmp_path, _entry("acme", acme))

    mapped = install_catalogue_mappings(pool, {}, {"ghost-ns": "nope"})
    hit = mapped.lookup("s", namespace="acme-eval")
    assert hit is not None and hit.catalogue.entry.key == "acme"
    assert record_resolved_mappings(mapped) == {}


# --- the server's resolved-mappings record is the truth ---------------------


def test_a_client_supplied_resolved_mappings_file_is_overwritten(tmp_path):
    """A gb-resolved-mappings.yaml in the build directory is replaced by the
    server's own record, never trusted as extracted."""
    acme1, acme2 = _two_aliases(tmp_path)
    pool = _pool(tmp_path, _entry("acme1", acme1), _entry("acme2", acme2))
    mapped = install_catalogue_mappings(pool, {"acme-eval": "acme2"}, {})
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / RESOLVED_MAPPINGS_FILE).write_text(
        "acme-eval: {target: evil, origin: run-flag}\n"
    )

    SpaceURI.set_catalogues(mapped)
    try:
        mapped.lookup("s", namespace="acme-eval")
        assert write_resolved_mappings(build_dir)
    finally:
        SpaceURI.set_catalogues(None)

    assert yaml.safe_load((build_dir / RESOLVED_MAPPINGS_FILE).read_text()) == {
        "acme-eval": {"target": "acme2", "origin": "run-flag"}
    }
