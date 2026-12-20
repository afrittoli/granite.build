#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Security behaviour of catalogue namespace mappings (NS-4 review fixes).

A mapping only chooses among the space's verified catalogues: the
``--disambiguate-by-commit`` pick must not choose a catalogue the recipe pin
does not name or one that only verified under policy ``warn``, a mapping must
not choose one either, a locked space refuses a build's choosing any catalogue
itself (an overriding ``--catalogue`` flag, a mapping without a default,
``--disambiguate-by-commit``), and the server's own resolved-mappings record
is the truth, over anything a client put in the build archive.
"""

from base64 import b64decode
from pathlib import Path

import pytest
import yaml
from libgbtest.catalogue import release_catalogue

from gbcommon.catalogue.mappings import (
    CATALOGUE_MAPPINGS_FILE,
    dump_catalogue_mappings,
)
from gbcommon.catalogue.source import canonical_source
from gbcommon.uri.space import SpaceURI
from gbserver.build.space import Space
from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
    override_catalogue_settings,
)
from gbserver.catalogue.mappings import (
    RESOLVED_MAPPINGS_FILE,
    drop_client_resolved_mappings,
    install_build_mappings,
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


def _verification_warn_pool(
    tmp_path: Path, good, bad
) -> CataloguePool:
    """A pool of a verified and an unverified release of the same catalogue
    name, on a server whose policy is ``warn``."""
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
    return CataloguePool(
        [CatalogueEntry(**good.entry("good")), CatalogueEntry(**bad.entry("bad"))],
        CatalogueResolver(settings),
    )


def test_by_commit_refuses_a_candidate_with_verification_errors(tmp_path):
    """The commit disambiguation must not pick a candidate that only verified
    under policy warn, even when the recipe pin's commit names it."""
    good = release_catalogue(tmp_path, key_stem="good")
    bad = release_catalogue(tmp_path, sign=False, key_stem="bad")
    pool = _verification_warn_pool(tmp_path, good, bad)
    pin = RecipePin(
        entry=CatalogueEntry(**bad.entry("bad")),
        steps=[("eval/toy-accuracy", 1)],
    )
    pool = pool.with_recipe(Recipe(name="r", pins=[pin], description=""))

    mapped = install_catalogue_mappings(pool, {}, {}, by_commit=True)
    with pytest.raises(CatalogueError) as err:
        mapped.lookup("eval/toy-accuracy", namespace="acme-eval")
    assert "only accepted under policy warn" in str(err.value)


def test_by_commit_a_good_recipe_commit_pin_selects_its_candidate(tmp_path):
    """A recipe commit pin naming a verified candidate still picks it."""
    good = release_catalogue(tmp_path, key_stem="good")
    bad = release_catalogue(tmp_path, sign=False, key_stem="bad")
    pool = _verification_warn_pool(tmp_path, good, bad)
    pin = RecipePin(
        entry=CatalogueEntry(**good.entry("good")),
        steps=[("eval/toy-accuracy", 1)],
    )
    pool = pool.with_recipe(Recipe(name="r", pins=[pin], description=""))

    mapped = install_catalogue_mappings(pool, {}, {}, by_commit=True)
    hit = mapped.lookup("eval/toy-accuracy", namespace="acme-eval")
    assert hit is not None and hit.catalogue.entry.key == "good"
    assert hit.mapping_origin == "commit"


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
    assert "acme-eval" in str(err.value)

    mapped = install_catalogue_mappings(
        pool, {"acme-eval": "acme1"}, {"acme-eval": "acme1"}, locked=True
    )
    hit = mapped.lookup("s", namespace="acme-eval")
    assert hit is not None and hit.catalogue.entry.key == "acme1"


def test_locked_mappings_refuse_a_run_mapping_without_a_space_default(tmp_path):
    """A locked space has no default the build could override, so a run
    mapping for a namespace it never mapped is refused outright."""
    acme1, acme2 = _two_aliases(tmp_path)
    pool = _pool(tmp_path, _entry("acme1", acme1), _entry("acme2", acme2))

    with pytest.raises(CatalogueError) as err:
        install_catalogue_mappings(pool, {"acme-eval": "acme2"}, {}, locked=True)
    assert "catalogue mappings are locked" in str(err.value)
    assert "acme-eval" in str(err.value)


def test_locked_mappings_refuse_disambiguate_by_commit(tmp_path):
    """A locked space refuses --disambiguate-by-commit: the build may not
    choose a catalogue itself, not even through its recipe's commit."""
    acme1, acme2 = _two_aliases(tmp_path)
    pool = _pool(tmp_path, _entry("acme1", acme1), _entry("acme2", acme2))

    with pytest.raises(CatalogueError) as err:
        install_catalogue_mappings(pool, {}, {}, by_commit=True, locked=True)
    assert "catalogue mappings are locked" in str(err.value)
    assert "--disambiguate-by-commit" in str(err.value)


def test_locked_mappings_accept_a_run_mapping_naming_the_default_entry(tmp_path):
    """A run mapping that names the same entry the space's default does — here
    by its source uri rather than its key — repeats the default, not an
    override of it."""
    acme1, acme2 = _two_aliases(tmp_path)
    pool = _pool(tmp_path, _entry("acme1", acme1), _entry("acme2", acme2))

    target = canonical_source(f"file://{acme1}")
    mapped = install_catalogue_mappings(
        pool, {"acme-eval": target}, {"acme-eval": "acme1"}, locked=True
    )
    hit = mapped.lookup("s", namespace="acme-eval")
    assert hit is not None and hit.catalogue.entry.key == "acme1"


def _released_settings(
    tmp_path: Path, *released, **extra
) -> GBServerDeploymentSettings:
    """Settings trusting every ``released`` catalogue's signer and records."""
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(name="ci", public_key_file=str(r.public_key))
            for r in released
        ],
        catalogue_record_sources=[r.record_sources() for r in released],
    )
    values.update(extra)
    return GBServerDeploymentSettings(**values)


def test_a_locked_space_refuses_a_build_mapping(tmp_path, monkeypatch):
    """A space.yaml with catalogue_mappings_locked: true refuses the build's
    own --catalogue flag, through install_build_mappings."""
    monkeypatch.setenv("GB_HOME", str(tmp_path / "gbhome"))
    one = release_catalogue(tmp_path, key_stem="one")
    two = release_catalogue(tmp_path, key_stem="two")
    space = tmp_path / "space"
    space.mkdir()
    (space / "space.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "locked-space",
                "secret_manager": {"type": "local", "config": {}},
                "catalogues": [one.entry("acme1"), two.entry("acme2")],
                "catalogue_mappings": {"acme-eval": "acme1"},
                "catalogue_mappings_locked": True,
            }
        )
    )
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / CATALOGUE_MAPPINGS_FILE).write_text(
        dump_catalogue_mappings({"acme-eval": "acme2"}, False), encoding="utf-8"
    )

    with override_catalogue_settings(
        _released_settings(tmp_path, one, two, development_server=True)
    ):
        Space(f"file://{space}")
        try:
            assert SpaceURI.current_catalogues().mappings_locked
            with pytest.raises(CatalogueError) as err:
                install_build_mappings(build_dir)
            assert "catalogue mappings are locked" in str(err.value)
            assert "acme-eval" in str(err.value)
        finally:
            SpaceURI.set_catalogues(None)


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


def test_an_existing_record_is_kept_and_a_differing_resolution_goes_beside_it(
    tmp_path,
):
    """A gb-resolved-mappings.yaml an earlier run left is never overwritten:
    this run's mappings are written beside it, so the record of what the
    build used keeps its history."""
    acme1, acme2 = _two_aliases(tmp_path)
    pool = _pool(tmp_path, _entry("acme1", acme1), _entry("acme2", acme2))
    mapped = install_catalogue_mappings(pool, {"acme-eval": "acme2"}, {})
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / RESOLVED_MAPPINGS_FILE).write_text(
        "acme-eval: {target: acme1, origin: run-flag}\n"
    )

    SpaceURI.set_catalogues(mapped)
    try:
        mapped.lookup("s", namespace="acme-eval")
        assert write_resolved_mappings(build_dir)
    finally:
        SpaceURI.set_catalogues(None)

    assert yaml.safe_load((build_dir / RESOLVED_MAPPINGS_FILE).read_text()) == {
        "acme-eval": {"target": "acme1", "origin": "run-flag"}
    }
    assert yaml.safe_load(
        (build_dir / "gb-resolved-mappings.restart-1.yaml").read_text()
    ) == {"acme-eval": {"target": "acme2", "origin": "run-flag"}}


def test_drop_client_resolved_mappings_removes_the_file(tmp_path):
    """The helper removes a client-supplied record, and tolerates a build
    directory without one."""
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / RESOLVED_MAPPINGS_FILE).write_text(
        "acme-eval: {target: evil, origin: run-flag}\n"
    )
    assert drop_client_resolved_mappings(build_dir)
    assert not (build_dir / RESOLVED_MAPPINGS_FILE).exists()

    # Nothing to drop, not even in a directory that does not exist.
    assert not drop_client_resolved_mappings(build_dir)
    assert not drop_client_resolved_mappings(tmp_path / "missing")


def _extraction_runner(stored, prior_runs):
    """A stand-in runner whose build storage records archive updates."""
    from types import SimpleNamespace

    updates = []

    def update_fields(uuid, fields, **kwargs):
        updates.append(fields)
        return stored.model_copy(update=fields)

    runner = SimpleNamespace(
        stored_build=stored,
        storage=SimpleNamespace(
            build_storage=SimpleNamespace(update_fields=update_fields),
            target_storage=SimpleNamespace(
                get_by_where=lambda query: prior_runs,
            ),
        ),
    )
    return runner, updates


def test_extracting_a_build_archive_drops_a_client_record(tmp_path):
    """A first extraction drops a client-supplied resolved-mappings record
    even when no mapping is used, from the extracted directory and from the
    stored archive alike, so a restart can only ever read the server's own
    record back."""
    from gbserver.buildrunner.buildrunner import BuildRunner
    from gbserver.storage.stored_build import StoredBuild
    from gbserver.utils.archive import extract_archive

    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("name: b\n")
    (build_dir / RESOLVED_MAPPINGS_FILE).write_text(
        "acme-eval: {target: evil, origin: run-flag}\n"
    )
    stored = StoredBuild.create(
        name="b",
        space_name="s",
        source_uri="",
        username="u",
        build_yaml_path=build_dir / "build.yaml",
    )
    runner, updates = _extraction_runner(stored, prior_runs=[])

    extracted = tmp_path / "extracted"
    extracted.mkdir()
    assert BuildRunner._BuildRunner__extract_build_archive(runner, stored, extracted)
    assert (extracted / "build.yaml").is_file()
    assert not (extracted / RESOLVED_MAPPINGS_FILE).exists()

    # The stored archive is sanitized too: a restart must not find the
    # client's record in it.
    assert len(updates) == 1
    sanitized = tmp_path / "sanitized"
    sanitized.mkdir()
    assert extract_archive(b64decode(updates[0]["build_archive"]), sanitized)
    assert (sanitized / "build.yaml").is_file()
    assert not (sanitized / RESOLVED_MAPPINGS_FILE).exists()


def test_extracting_a_build_archive_keeps_the_record_on_a_restart(tmp_path):
    """A restart's extraction keeps the resolved-mappings record: the build
    already ran a target, so the record in the stored archive is the
    server's own, and the restart reads it back to resolve the same way."""
    from gbserver.buildrunner.buildrunner import BuildRunner
    from gbserver.storage.stored_build import StoredBuild
    from gbserver.storage.stored_target_run import StoredTargetRun
    from gbserver.types.status import Status

    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("name: b\n")
    (build_dir / RESOLVED_MAPPINGS_FILE).write_text(
        "acme-eval: {target: acme1, origin: run-flag}\n"
    )
    stored = StoredBuild.create(
        name="b",
        space_name="s",
        source_uri="",
        username="u",
        build_yaml_path=build_dir / "build.yaml",
    )
    prior = StoredTargetRun(
        build_id=stored.uuid, environment_uri="env://test", status=Status.FAILED
    )
    runner, updates = _extraction_runner(stored, prior_runs=[prior])

    extracted = tmp_path / "extracted"
    extracted.mkdir()
    assert BuildRunner._BuildRunner__extract_build_archive(runner, stored, extracted)
    assert (extracted / "build.yaml").is_file()
    assert (extracted / RESOLVED_MAPPINGS_FILE).is_file()
    assert updates == []  # nothing was dropped, so nothing was re-stored
