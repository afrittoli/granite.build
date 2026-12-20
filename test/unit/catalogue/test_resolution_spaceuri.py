#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for catalogue lookup in ``SpaceURI`` (``space://steps/...``)."""

import shutil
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


def test_qualified_catalogue_step_is_used_before_base_uris(tmp_path):
    cat = _make_catalogue(
        tmp_path / "acme", "acme", {"eval/toy": {1: {"bash": ["Bash"]}}}
    )
    base = _base(tmp_path, "eval/toy", "only-in-base")
    _use(base, _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/acme:eval/toy")) == "acme:bash:1"
    # a step no catalogue has still comes from base_uris, exactly as today
    assert _marker(_resolve("space://steps/only-in-base")) == "base:only-in-base"


def test_without_catalogues_base_uris_resolve_as_today(tmp_path):
    base = _base(tmp_path, "eval/toy")
    _use(base, None)
    assert _marker(_resolve("space://steps/eval/toy")) == "base:eval/toy"


def test_qualified_catalogue_step_picks_the_named_catalogue(tmp_path):
    one = _make_catalogue(tmp_path / "one", "one", {"s": {1: {"bash": ["Bash"]}}})
    two = _make_catalogue(tmp_path / "two", "two", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, one, two))
    assert _marker(_resolve("space://steps/one:s")) == "one:bash:1"
    assert _marker(_resolve("space://steps/two:s")) == "two:bash:1"


def test_later_catalogue_serves_what_the_first_lacks(tmp_path):
    one = _make_catalogue(tmp_path / "one", "one", {"a": {1: {"bash": ["Bash"]}}})
    two = _make_catalogue(tmp_path / "two", "two", {"b": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, one, two))
    assert _marker(_resolve("space://steps/two:b")) == "two:bash:1"


def test_highest_major_without_at_major(tmp_path):
    cat = _make_catalogue(
        tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}, 2: {"bash": ["Bash"]}}}
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/acme:s")) == "acme:bash:2"
    assert _marker(_resolve("space://steps/acme:s@1")) == "acme:bash:1"
    assert _marker(_resolve("space://steps/acme:s@2")) == "acme:bash:2"


def test_major_is_matched_per_catalogue_in_order(tmp_path):
    one = _make_catalogue(tmp_path / "one", "one", {"s": {1: {"bash": ["Bash"]}}})
    two = _make_catalogue(tmp_path / "two", "two", {"s": {2: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, one, two))
    assert _marker(_resolve("space://steps/one:s")) == "one:bash:1"
    assert _marker(_resolve("space://steps/two:s@2")) == "two:bash:2"


def test_unknown_major_is_an_error_naming_the_catalogue(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    # even though base_uris has a step of that name: the catalogue has it, at no such major
    _use(_base(tmp_path, "s"), _pool(tmp_path, cat))
    with pytest.raises(ValueError, match="no major 3") as err:
        _resolve("space://steps/acme:s@3")
    assert isinstance(err.value, CatalogueError) and "'acme'" in str(err.value)


def test_malformed_major(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, cat))
    with pytest.raises(ValueError, match="Invalid step major"):
        _resolve("space://steps/acme:s@x")


def test_implementation_follows_the_active_environment(tmp_path):
    cat = _make_catalogue(
        tmp_path / "acme",
        "acme",
        {"s": {1: {"bash": ["Bash"], "sky": ["Skypilot", "K8s"]}}},
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/acme:s", "Bash")) == "acme:bash:1"
    assert _marker(_resolve("space://steps/acme:s", "Skypilot")) == "acme:sky:1"
    assert _marker(_resolve("space://steps/acme:s", "K8s")) == "acme:sky:1"
    with pytest.raises(ValueError, match="no implementation for environment Lsf"):
        _resolve("space://steps/acme:s", "Lsf")


def test_more_specific_implementation_wins_and_ties_are_ambiguous(tmp_path):
    cat = _make_catalogue(
        tmp_path / "acme",
        "acme",
        {"s": {1: {"generic": ["Bash", "K8s"], "exact": ["Bash"]}}},
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/acme:s", "Bash")) == "acme:exact:1"
    assert _marker(_resolve("space://steps/acme:s", "K8s")) == "acme:generic:1"
    tie = _make_catalogue(
        tmp_path / "tie", "tie", {"t": {1: {"a": ["Bash"], "b": ["Bash"]}}}
    )
    _use(_base(tmp_path), _pool(tmp_path, tie))
    with pytest.raises(ValueError, match="Ambiguous space uri"):
        _resolve("space://steps/tie:t", "Bash")


def test_implementation_must_implement_the_step_and_major(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    path = cat / "s" / "bash" / "step.yaml"
    data = yaml.safe_load(path.read_text())
    data["implements"] = "s@2"
    path.write_text(yaml.safe_dump(data))
    _use(_base(tmp_path), _pool(tmp_path, cat))
    with pytest.raises(ValueError, match="no implementation"):
        _resolve("space://steps/acme:s")


def test_resolved_step_looks_like_a_base_uri_step(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, cat))
    path = _resolve("space://steps/acme:s")
    assert (path / "step.yaml").is_file()  # a dir holding step.yaml, as for base_uris
    assert path == cat / "s" / "bash"


def test_sub_asset_path_inside_the_implementation(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, cat))
    assert (
        _resolve("space://steps/acme:s/marker.txt")
        == cat / "s" / "bash" / "marker.txt"
    )
    assert (
        _resolve("space://steps/acme:s@1/marker.txt")
        == cat / "s" / "bash" / "marker.txt"
    )
    with pytest.raises(ValueError):
        _resolve("space://steps/acme:s/../../x")


def test_set_baseuris_drops_the_previous_spaces_catalogues(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    base = _base(tmp_path, "s")
    _use(base, _pool(tmp_path, cat))
    assert _marker(_resolve("space://steps/acme:s")) == "acme:bash:1"
    _use(base, None)
    assert _marker(_resolve("space://steps/s")) == "base:s"


def test_lineage_is_recorded_for_the_resolved_step(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path, "other"), _pool(tmp_path, cat))
    _resolve("space://steps/acme:s")
    _resolve("space://steps/other")
    lineage = SpaceURI.catalogue_lineage("space://steps/acme:s")
    assert lineage["catalogue"] == "acme" and lineage["step"] == "s"
    assert lineage["major"] == 1 and lineage["signer"] == "unreleased"
    assert lineage["content_hash"].startswith("sha256:")
    assert lineage["namespace"] == "acme"
    assert lineage["local_name"] == "acme"
    assert lineage["source"] == ""
    assert "mapping" not in lineage
    assert SpaceURI.catalogue_lineage("space://steps/other") is None


def test_unqualified_catalogue_step_lineage_names_its_catalogue(tmp_path):
    cat = _make_catalogue(
        tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}
    )
    hit = _pool(tmp_path, cat).lookup("s")
    assert hit is not None
    lineage = hit.lineage()
    assert lineage["namespace"] == "acme-eval"
    assert lineage["local_name"] == "acme"
    assert lineage["source"] == ""
    assert "mapping" not in lineage


def test_broken_catalogue_fails_resolution_with_its_name(tmp_path):
    cat = _make_catalogue(tmp_path / "acme", "acme", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool(tmp_path, cat)
    (cat / "catalogue.yaml").unlink()
    _use(_base(tmp_path, "s"), pool)
    with pytest.raises(ValueError, match="'acme'"):
        _resolve("space://steps/acme:s")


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
    path = _resolve("space://steps/acme-eval:eval/toy-accuracy")
    assert path.name == "bash" and (path / "step.yaml").is_file()
    assert str(tmp_path / "store") in str(path)
    lineage = SpaceURI.catalogue_lineage("space://steps/acme-eval:eval/toy-accuracy")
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
        "resolution": "catalogue",
        "namespace": "acme-eval",
        "local_name": "acme-eval",
        "source": released.source,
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


# --- Qualified catalogue syntax tests (NS-4 part 1) ---


def test_qualified_catalogue_step_resolves_from_named_catalogue(tmp_path):
    """space://steps/<catalogue>:<step> resolves only from that catalogue."""
    acme = _make_catalogue(
        tmp_path / "acme", "acme-eval", {"eval/toy": {1: {"bash": ["Bash"]}}}
    )
    other = _make_catalogue(
        tmp_path / "other", "other-cat", {"eval/toy": {1: {"bash": ["Bash"]}}}
    )
    base = _base(tmp_path)
    _use(base, _pool(tmp_path, acme, other))

    # Qualified URI picks the named catalogue
    assert _marker(_resolve("space://steps/acme-eval:eval/toy")) == "acme-eval:bash:1"
    # Other catalogue has same step but is not searched
    assert _marker(_resolve("space://steps/other-cat:eval/toy")) == "other-cat:bash:1"


def test_qualified_catalogue_step_with_major(tmp_path):
    """Qualified URI with @major works."""
    cat = _make_catalogue(
        tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}, 2: {"bash": ["Bash"]}}}
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))

    assert _marker(_resolve("space://steps/acme-eval:s@1")) == "acme-eval:bash:1"
    assert _marker(_resolve("space://steps/acme-eval:s@2")) == "acme-eval:bash:2"


def test_qualified_catalogue_step_with_subpath(tmp_path):
    """Qualified URI with sub-asset path works."""
    cat = _make_catalogue(
        tmp_path / "acme", "acme-eval", {"eval/toy": {1: {"bash": ["Bash"]}}}
    )
    _use(_base(tmp_path), _pool(tmp_path, cat))

    path = _resolve("space://steps/acme-eval:eval/toy/marker.txt")
    assert path == cat / "eval/toy" / "bash" / "marker.txt"


def test_qualified_catalogue_step_namespace_not_found_error(tmp_path):
    """Qualified URI with unknown namespace raises error naming the namespace."""
    cat = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, cat))

    with pytest.raises(ValueError, match="has no catalogue 'unknown'"):
        _resolve("space://steps/unknown:s")
    # The error message should include the namespace and space name
    with pytest.raises(ValueError) as err:
        _resolve("space://steps/unknown:s")
    assert "unknown" in str(err.value)
    assert "(unnamed)" in str(err.value)


def test_qualified_catalogue_step_namespace_alias_error(tmp_path):
    """Qualified URI with namespace that has multiple entries (aliases) errors."""
    # Two entries with records naming the same catalogue name
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, acme1, acme2))

    with pytest.raises(ValueError, match="namespace 'acme-eval' has aliases"):
        _resolve("space://steps/acme-eval:s")
    # The error message should include the namespace and space name
    with pytest.raises(ValueError) as err:
        _resolve("space://steps/acme-eval:s")
    assert "acme-eval" in str(err.value)
    assert "aliases" in str(err.value)
    assert "(unnamed)" in str(err.value)


def test_unqualified_step_resolves_from_the_spaces_own_steps_only(tmp_path):
    """Unqualified space://steps/<step> never searches pinned catalogues."""
    acme = _make_catalogue(
        tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}
    )
    base = _base(tmp_path, "s")
    _use(base, _pool(tmp_path, acme))

    # The space's own step wins; the pinned catalogue is not searched.
    assert _marker(_resolve("space://steps/s")) == "base:s"


def test_unqualified_step_miss_hints_the_qualified_form(tmp_path):
    """A miss hints the qualified form when one pinned catalogue has it."""
    acme = _make_catalogue(
        tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}}
    )
    _use(_base(tmp_path), _pool(tmp_path, acme))

    with pytest.raises(
        ValueError,
        match=r"step s is not in the space's own steps; "
        r"did you mean acme-eval:s@1\?",
    ):
        _resolve("space://steps/s")


def test_unqualified_step_miss_with_several_catalogues_has_no_hint(tmp_path):
    """No qualified form is suggested when several catalogues have the step."""
    one = _make_catalogue(tmp_path / "one", "one", {"s": {1: {"bash": ["Bash"]}}})
    two = _make_catalogue(tmp_path / "two", "two", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, one, two))

    with pytest.raises(ValueError, match="Unresolvable space uri"):
        _resolve("space://steps/s")


def test_gb_namespace_qualified_is_refused_with_the_unqualified_hint(tmp_path):
    """space://steps/gb:<step> is refused like any unknown namespace.

    The 'gb' name is reserved for a catalogue published by the Granite.build
    project; no pinned catalogue may be named it. The error hints that the
    unqualified space://steps/<step> resolves the space's own steps.
    """
    cat = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    base = _base(tmp_path, "s")
    _use(base, _pool(tmp_path, cat))

    with pytest.raises(ValueError) as err:
        _resolve("space://steps/gb:s")
    message = str(err.value)
    assert "'gb' is reserved for a catalogue published by the Granite.build project" in message
    assert "unqualified space://steps/<step> resolves the space's own steps" in message


def test_invalid_catalogue_namespace_format(tmp_path):
    """Invalid namespace format (not matching [a-z0-9][a-z0-9-]*) is rejected."""
    cat = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, cat))

    # Uppercase not allowed
    with pytest.raises(ValueError, match="Invalid catalogue namespace"):
        _resolve("space://steps/Acme-Eval:s")
    # Underscore not allowed
    with pytest.raises(ValueError, match="Invalid catalogue namespace"):
        _resolve("space://steps/acme_eval:s")
    # Empty namespace
    with pytest.raises(ValueError, match="Invalid catalogue namespace"):
        _resolve("space://steps/:s")


def test_qualified_catalogue_step_never_falls_back_to_base_uris(tmp_path):
    """A qualified URI that misses in the named catalogue errors, never falls back."""
    cat = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    base = _base(tmp_path, "t")  # base has 't', acme-eval does not
    _use(base, _pool(tmp_path, cat))

    # Qualified URI for non-existent step in acme-eval should error, not fall back to base
    with pytest.raises(ValueError, match="not found in catalogue 'acme-eval'"):
        _resolve("space://steps/acme-eval:t")


def test_qualified_catalogue_step_error_names_namespace_and_space(tmp_path):
    """Qualified URI miss names the namespace and space in the error."""
    cat = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    _use(_base(tmp_path), _pool(tmp_path, cat))

    with pytest.raises(ValueError) as err:
        _resolve("space://steps/acme-eval:missing")
    # The error should mention the namespace and space
    assert "acme-eval" in str(err.value)
    assert "missing" in str(err.value)
    assert "(unnamed)" in str(err.value)


# --- CataloguePool.lookup(namespace=...) tests ---


def test_pool_lookup_namespace_finds_catalogue(tmp_path):
    """CataloguePool.lookup with namespace finds the matching catalogue."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"eval/toy": {1: {"bash": ["Bash"]}}})
    other = _make_catalogue(tmp_path / "other", "other-cat", {"eval/toy": {1: {"bash": ["Bash"]}}})
    pool = _pool(tmp_path, acme, other)

    hit = pool.lookup("eval/toy", namespace="acme-eval")
    assert hit is not None
    # The entry's key is its local name ('acme'), not the catalogue it holds
    # ('acme-eval').
    assert hit.catalogue.entry.key == "acme"
    assert hit.step.name == "eval/toy"
    assert hit.step.major == 1


def test_pool_lookup_namespace_not_found_raises(tmp_path):
    """CataloguePool.lookup with unknown namespace raises CatalogueError."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool(tmp_path, acme)

    with pytest.raises(CatalogueError, match="has no catalogue 'unknown'"):
        pool.lookup("s", namespace="unknown")
    with pytest.raises(CatalogueError) as err:
        pool.lookup("s", namespace="unknown")
    assert "unknown" in str(err.value)
    assert "(unnamed)" in str(err.value)


def test_pool_lookup_namespace_alias_raises(tmp_path):
    """CataloguePool.lookup with namespace that has aliases raises CatalogueError."""
    acme1 = _make_catalogue(tmp_path / "acme1", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    acme2 = _make_catalogue(tmp_path / "acme2", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool(tmp_path, acme1, acme2)

    with pytest.raises(CatalogueError, match="namespace 'acme-eval' has aliases"):
        pool.lookup("s", namespace="acme-eval")
    with pytest.raises(CatalogueError) as err:
        pool.lookup("s", namespace="acme-eval")
    assert "acme-eval" in str(err.value)
    assert "aliases" in str(err.value)
    assert "(unnamed)" in str(err.value)


def test_pool_lookup_namespace_gb_is_refused(tmp_path):
    """CataloguePool.lookup with namespace 'gb' is refused (reserved name)."""
    acme = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool(tmp_path, acme)

    with pytest.raises(CatalogueError) as err:
        pool.lookup("s", namespace="gb")
    assert "reserved for the Granite.build project" in str(err.value)


def test_pool_lookup_namespace_with_major(tmp_path):
    """CataloguePool.lookup with namespace and major works."""
    cat = _make_catalogue(
        tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}, 2: {"bash": ["Bash"]}}}
    )
    pool = _pool(tmp_path, cat)

    hit = pool.lookup("s", major=1, namespace="acme-eval")
    assert hit is not None
    assert hit.step.major == 1

    hit = pool.lookup("s", major=2, namespace="acme-eval")
    assert hit is not None
    assert hit.step.major == 2


def test_pool_lookup_namespace_unknown_major_raises(tmp_path):
    """CataloguePool.lookup with namespace and unknown major raises."""
    cat = _make_catalogue(tmp_path / "acme", "acme-eval", {"s": {1: {"bash": ["Bash"]}}})
    pool = _pool(tmp_path, cat)

    with pytest.raises(CatalogueError, match="no major 3"):
        pool.lookup("s", major=3, namespace="acme-eval")


# --- A qualified lookup reads only its own namespace's records ---


def _released_settings(tmp_path: Path, *released) -> GBServerDeploymentSettings:
    """Settings trusting every released catalogue's key and record source."""
    return GBServerDeploymentSettings(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(name=f"ci-{index}", public_key_file=str(r.public_key))
            for index, r in enumerate(released)
        ],
        catalogue_record_sources=[r.record_sources() for r in released],
    )


def _two_released_catalogues(tmp_path: Path):
    """Two released catalogues of different names, with distinct keys."""
    acme = release_catalogue(tmp_path, source="acme-eval-steps", key_stem="acme")
    core = release_catalogue(tmp_path, source="granite-core", key_stem="core")
    return acme, core


def test_unreachable_catalogue_does_not_block_another_namespace(tmp_path, caplog):
    """A qualified lookup of one namespace need not read the others' records.

    Two pinned catalogues; the record source of the one pinned as 'core-pin'
    (a release of catalogue 'core') is gone, so its record cannot be read.
    A qualified lookup of 'acme-eval' skips it — its space.yaml pin declares
    another catalogue name — and succeeds; a lookup of 'core' could resolve
    to it, so it fails, and the failure is logged.
    """
    acme, core = _two_released_catalogues(tmp_path)
    pool = CataloguePool(
        parse_catalogue_entries([acme.entry("acme-eval"), core.entry("core-pin")]),
        CatalogueResolver(_released_settings(tmp_path, acme, core)),
    )
    shutil.rmtree(core.records)
    _use(_base(tmp_path), pool)

    # The other namespace resolves without reading the broken pin's record.
    path = _resolve("space://steps/acme-eval:eval/toy-accuracy")
    assert (path / "step.yaml").is_file()
    lineage = SpaceURI.catalogue_lineage("space://steps/acme-eval:eval/toy-accuracy")
    assert lineage["catalogue"] == "acme-eval"
    assert lineage["verification"] == "verified"

    # A lookup that could resolve to the broken pin fails, and is logged.
    with pytest.raises(CatalogueError, match="'core-pin'") as err:
        _resolve("space://steps/core:misc/echo")
    assert "acme-eval" not in str(err.value)
    assert any(
        "which namespace 'core' could resolve to" in record.getMessage()
        for record in caplog.records
    )


def test_unreachable_catalogue_declared_by_local_name_only(tmp_path):
    """A local ``name`` the record must match also rules out other namespaces.

    The broken pin declares no ``catalogue``; its local name 'core' is what
    the record is checked against, so a lookup of 'acme-eval' skips it and
    a lookup of 'core' fails.
    """
    acme, core = _two_released_catalogues(tmp_path)
    pool = CataloguePool(
        parse_catalogue_entries(
            [
                acme.entry("acme-eval"),
                {
                    "name": "core",
                    "uri": core.uri,
                    "version": core.version,
                    "commit": core.commit,
                },
            ]
        ),
        CatalogueResolver(_released_settings(tmp_path, acme, core)),
    )
    shutil.rmtree(core.records)

    hit = pool.lookup("eval/toy-accuracy", namespace="acme-eval")
    assert hit is not None and hit.step.name == "eval/toy-accuracy"
    with pytest.raises(CatalogueError, match="'core'"):
        pool.lookup("misc/echo", namespace="core")


def test_unreachable_keyless_catalogue_fails_every_namespace(tmp_path):
    """An entry whose name is only in its record stays a candidate everywhere.

    A keyless pin (neither ``name`` nor ``catalogue``) names its catalogue
    only in the release record, so a lookup of any namespace must read it:
    when the record cannot be read, the lookup fails even for a namespace
    another pin serves.
    """
    acme, core = _two_released_catalogues(tmp_path)
    pool = CataloguePool(
        parse_catalogue_entries(
            [
                acme.entry("acme-eval"),
                {
                    "uri": core.uri,
                    "version": core.version,
                    "commit": core.commit,
                },
            ]
        ),
        CatalogueResolver(_released_settings(tmp_path, acme, core)),
    )
    shutil.rmtree(core.records)

    with pytest.raises(CatalogueError):
        pool.lookup("eval/toy-accuracy", namespace="acme-eval")
