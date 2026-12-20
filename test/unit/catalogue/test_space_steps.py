#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Space steps are legacy resolution, not a catalogue (NS-5).

An unqualified ``space://steps/<step>`` resolves the space's own steps (the
space's ``steps/``, its ``base_uris`` and the builtins); the reserved name
``gb`` names no catalogue, the ``catalogue_space_steps`` setting can turn the
path off, and every step records how it resolved in its lineage.
"""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List

import pytest
import yaml

from gbcommon.catalogue.mappings import (
    RESERVED_CATALOGUE_NAME,
    CatalogueMappingError,
    dump_catalogue_mappings,
    load_catalogue_mappings,
)
from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI, UndefinedSpaceVariable
from gbserver.build.build import Build
from gbserver.build.space import Space
from gbserver.build.targetstep import _step_resolution
from gbserver.build.targetsteprun import TargetStepRun
from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
    override_catalogue_settings,
    parse_catalogue_entries,
)
from gbserver.catalogue.config import check_record_identity
from gbserver.types.buildconfig import reject_host_file_uri, space_steps_refusal
from gbserver.types.constants import CODE_GBSERVER_BUILTINS_DIR
from gbserver.types.deployment import GBServerDeploymentSettings

pytestmark = pytest.mark.standalone


@pytest.fixture(autouse=True)
def _reset_space_uri():
    yield
    SpaceURI.set_baseuris(["file:"], {})


# -- the reserved name --------------------------------------------------------


def test_gb_is_refused_as_an_entry_key():
    """A space entry keyed 'gb' is refused at parse time."""
    with pytest.raises(CatalogueError, match="reserved for the Granite.build project"):
        parse_catalogue_entries(
            [
                {
                    "name": RESERVED_CATALOGUE_NAME,
                    "uri": "git+https://example.com/gb",
                    "version": "1.0.0",
                    "commit": "a" * 40,
                }
            ]
        )


def test_gb_is_refused_as_a_record_catalogue():
    """A release record naming catalogue 'gb' is refused."""
    entry = CatalogueEntry(
        name="acme",
        uri="git+https://example.com/acme",
        version="1.0.0",
        commit="a" * 40,
    )
    record = SimpleNamespace(catalogue=RESERVED_CATALOGUE_NAME, source="")
    with pytest.raises(CatalogueError, match="reserved for the Granite.build project"):
        check_record_identity(entry, record)


def test_gb_is_refused_as_a_mapping_namespace():
    """A mappings file mapping the 'gb' namespace is refused."""
    text = dump_catalogue_mappings({RESERVED_CATALOGUE_NAME: "acme"})
    with pytest.raises(CatalogueMappingError, match="reserved for the Granite.build"):
        load_catalogue_mappings(text)


# -- catalogue_space_steps: the refusal helper --------------------------------


def _file_uri(path: Path):
    return URI.get_uri(path.resolve().as_uri())


def test_refuse_rejects_an_unqualified_space_step(tmp_path):
    """Under refuse, an unqualified non-builtin step gets the pin-a-catalogue error."""
    resolved = _file_uri(tmp_path)  # a base_uris step, not a builtin
    settings = GBServerDeploymentSettings(catalogue_space_steps="refuse")
    with override_catalogue_settings(settings):
        refusal = space_steps_refusal("space://steps/eval/toy-accuracy@1", resolved)
    assert refusal == (
        "step eval/toy-accuracy@1: space steps are turned off on this server "
        "(catalogue_space_steps: refuse); pin a catalogue that provides it and "
        "write space://steps/<catalogue>:<step>@<major>"
    )


def test_refuse_rejects_a_templated_space_step_ref(tmp_path):
    """Under refuse, a template cannot hide an unqualified space step.

    The refusal check renders the reference with the same ``fill_template``
    the resolver uses, so all three bypass forms -- a templated ``steps/``
    prefix, a Jinja comment dissolving into the URI, and a templated scheme
    -- are refused like their plain form.
    """
    resolved = _file_uri(tmp_path)  # a base_uris step, not a builtin
    settings = GBServerDeploymentSettings(catalogue_space_steps="refuse")
    with override_catalogue_settings(settings):
        for uri in (
            "space://{{ 'steps' }}/mystep",
            "space://steps/mystep{# : #}",
            "{{ 'space' }}://steps/mystep",
        ):
            refusal = space_steps_refusal(uri, resolved)
            assert refusal is not None, uri
            assert "space steps are turned off on this server" in refusal


def test_refuse_allows_a_builtin_step():
    """A builtin step is always allowed, whatever the setting."""
    resolved = _file_uri(CODE_GBSERVER_BUILTINS_DIR / "steps" / "bash")
    settings = GBServerDeploymentSettings(catalogue_space_steps="refuse")
    with override_catalogue_settings(settings):
        assert space_steps_refusal("space://steps/command", resolved) is None


def test_refuse_allows_a_qualified_catalogue_step(tmp_path):
    """A qualified reference is not a space step, so refuse does not touch it."""
    resolved = _file_uri(tmp_path)
    settings = GBServerDeploymentSettings(catalogue_space_steps="refuse")
    with override_catalogue_settings(settings):
        assert space_steps_refusal("space://steps/acme-eval:s@1", resolved) is None


def test_allow_keeps_the_space_steps_path(tmp_path):
    """The default setting keeps the legacy space-steps path."""
    resolved = _file_uri(tmp_path)
    settings = GBServerDeploymentSettings(catalogue_space_steps="allow")
    with override_catalogue_settings(settings):
        assert space_steps_refusal("space://steps/s", resolved) is None


def test_refuse_rejects_a_space_steps_validator_or_monitor_ref():
    """Under refuse, a validator_uri or monitor ref cannot be a space step.

    A step.yaml ``validator_uri`` or monitor ``ref`` resolves through the
    same space-steps path a build.yaml ``step_uri`` does, so under refuse an
    unqualified ``space://steps/...`` ref is refused there too, rendered
    first like the step check.
    """
    settings = GBServerDeploymentSettings(catalogue_space_steps="refuse")
    with override_catalogue_settings(settings):
        for field in ("validator_uri", "monitor ref"):
            with pytest.raises(ValueError, match="space steps are turned off"):
                reject_host_file_uri("space://{{ 'steps' }}/mystep", field)


def test_allow_keeps_space_steps_validator_and_monitor_refs():
    """The default setting keeps validator/monitor refs into space steps."""
    settings = GBServerDeploymentSettings(catalogue_space_steps="allow")
    with override_catalogue_settings(settings):
        reject_host_file_uri("space://steps/mystep", "validator_uri")


def test_refuse_reports_an_undefined_space_variable_as_a_value_error(monkeypatch):
    """Under refuse, a ref using an undefined space variable is a ValueError.

    The refusal renders the reference with the same strict ``fill_template``
    the resolver uses, so a ref naming a variable the space doesn't define
    fails that render -- which would otherwise escape as a RuntimeError (or
    an UndefinedSpaceVariable), not the ValueError ``reject_host_file_uri``
    documents. The refusal stands, as a ValueError naming the field and the
    undefined variable.
    """
    monkeypatch.setattr(
        URI,
        "get_space_config",
        lambda: {"space": {"name": "sp", "variables": {"steps": "steps"}}},
    )
    settings = GBServerDeploymentSettings(catalogue_space_steps="refuse")
    with override_catalogue_settings(settings):
        for field in ("validator_uri", "monitor ref"):
            with pytest.raises(ValueError, match=f"{field} .*undefined_step"):
                reject_host_file_uri(
                    "space://{{ space.variables.steps }}"
                    "/{{ space.variables.undefined_step }}",
                    field,
                )


def test_refuse_wraps_an_undefined_space_variable_error(monkeypatch):
    """An UndefinedSpaceVariable raised by the render is wrapped the same way.

    The render can fail the variable check before it fails the fill; that
    exception is a ValueError already, but without the field name, so it is
    re-raised with the field and the variable named too.
    """
    monkeypatch.setattr(
        URI,
        "get_space_config",
        lambda: {"space": {"name": "sp", "variables": {"steps": "steps"}}},
    )

    def _raise(templ, data, strict=False):
        raise UndefinedSpaceVariable(
            "URI uses the space variable(s) undefined_step, which space 'sp' "
            "does not define"
        )

    monkeypatch.setattr(
        "gbserver.types.buildconfig.fill_template", _raise
    )
    settings = GBServerDeploymentSettings(catalogue_space_steps="refuse")
    with override_catalogue_settings(settings):
        with pytest.raises(ValueError, match="monitor ref .*undefined_step"):
            reject_host_file_uri(
                "space://{{ space.variables.undefined_step }}", "monitor ref"
            )


# -- catalogue_space_steps: build validation ----------------------------------

#: The demo toy step, a complete custom step for the Bash env class.
_TOY_ACCURACY = "eval/toy-accuracy"
_REPO = Path(__file__).resolve().parents[3]
_DEMO_STEPS = _REPO / "demo" / "catalogue" / "repos" / "acme-eval-steps"


def _base(tmp_path: Path) -> Path:
    """A base_uris directory holding the demo toy step as a space step."""
    base = tmp_path / "base"
    (base / "steps").mkdir(parents=True)
    shutil.copytree(
        _DEMO_STEPS / _TOY_ACCURACY, base / "steps" / _TOY_ACCURACY
    )
    return base


def _space_dir(tmp_path: Path, base: Path, catalogues: List[Dict] = None) -> Path:
    """A space whose base_uris hold ``base`` and whose catalogues are ``catalogues``."""
    space_dir = tmp_path / "space"
    space_dir.mkdir()
    space = {
        "name": "space-steps-test",
        "secret_manager": {"type": "local", "config": {}},
        "base_uris": [base.resolve().as_uri()],
    }
    if catalogues is not None:
        space["catalogues"] = catalogues
    (space_dir / "space.yaml").write_text(yaml.safe_dump(space))
    return space_dir


def _build_dir(tmp_path: Path, step_uri: str, config: Dict = None) -> Path:
    """A one-target build whose only step is ``step_uri``."""
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "environment.yaml").write_text("name: e\ntype: Bash\nconfig: {}\n")
    step = {"step_uri": step_uri}
    if config is not None:
        step["config"] = config
    (build_dir / "build.yaml").write_text(
        yaml.safe_dump(
            {
                "granite.build": {
                    "name": "space-steps-build",
                    "targets": {
                        "t": {
                            "environment_uri": "file:.",
                            "steps": [step],
                        }
                    },
                }
            }
        )
    )
    return build_dir


def _make_catalogue(root: Path, name: str) -> Path:
    """A file:// catalogue holding one step ``s`` for the Bash env class."""
    root.mkdir(parents=True)
    (root / "catalogue.yaml").write_text(f"name: {name}\nversion: 1.0.0\n")
    step_dir = root / "s"
    step_dir.mkdir()
    (step_dir / "definition.yaml").write_text(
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
    (step_dir / "bash").mkdir()
    (step_dir / "bash" / "step.yaml").write_text(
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


def _validate(tmp_path: Path, build_dir: Path, space_dir: Path, **settings):
    """Create and validate a build against ``space_dir``; return its errors."""
    values = dict(catalogue_space_steps="refuse")
    values.update(settings)
    with override_catalogue_settings(GBServerDeploymentSettings(**values)):
        try:
            build = Build(
                build_dir=build_dir,
                space=Space(space_dir.resolve().as_uri()),
                workspace_dir=tmp_path / "ws",
            )
        except ValueError as exc:
            # A refusal can surface while the build is created.
            return [str(exc.__cause__ or exc)]
        errors = build.validate()
    return [str(error.error) for error in errors.errors]


def test_validation_refuses_an_unqualified_space_step(tmp_path, monkeypatch):
    """Under refuse, a build using an unqualified non-builtin step is invalid."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = _base(tmp_path)
    space_dir = _space_dir(tmp_path, base)
    build_dir = _build_dir(tmp_path, f"space://steps/{_TOY_ACCURACY}")

    errors = _validate(tmp_path, build_dir, space_dir)

    assert any(
        f"step {_TOY_ACCURACY}: space steps are turned off on this server "
        "(catalogue_space_steps: refuse)" in error
        for error in errors
    )


def test_validation_refuses_a_templated_space_step_ref(tmp_path, monkeypatch):
    """Under refuse, a templated step_uri cannot bypass the refusal.

    The resolver renders the URI before resolving it, so the refusal check
    runs on the rendered string too: the same step, referenced through a
    template, is refused exactly like its plain form.
    """
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = _base(tmp_path)
    space_dir = _space_dir(tmp_path, base)
    build_dir = _build_dir(tmp_path, f"space://{{{{ 'steps' }}}}/{_TOY_ACCURACY}")

    errors = _validate(tmp_path, build_dir, space_dir)

    assert any(
        f"step {_TOY_ACCURACY}: space steps are turned off on this server "
        "(catalogue_space_steps: refuse)" in error
        for error in errors
    )


def test_validation_allows_a_builtin_step_under_refuse(tmp_path, monkeypatch):
    """A builtin step (command) is allowed under refuse."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = tmp_path / "base"
    base.mkdir()  # no steps: command comes from the builtins
    space_dir = _space_dir(tmp_path, base)
    build_dir = _build_dir(
        tmp_path,
        "space://steps/command",
        config={"command_config": {"command": "echo hi"}},
    )

    errors = _validate(tmp_path, build_dir, space_dir)

    assert not errors


def test_validation_allows_a_qualified_catalogue_step_under_refuse(
    tmp_path, monkeypatch
):
    """A qualified catalogue reference is allowed under refuse."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = tmp_path / "base"
    base.mkdir()
    space_dir = _space_dir(
        tmp_path, base, catalogues=[{"name": "acme-eval", "uri": _DEMO_STEPS.resolve().as_uri()}]
    )
    build_dir = _build_dir(tmp_path, f"space://steps/acme-eval:{_TOY_ACCURACY}@1")

    errors = _validate(
        tmp_path,
        build_dir,
        space_dir,
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )

    assert not any("space steps are turned off" in error for error in errors)


def test_validation_keeps_an_unqualified_space_step_under_allow(tmp_path, monkeypatch):
    """The default setting keeps the space-steps path."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = _base(tmp_path)
    space_dir = _space_dir(tmp_path, base)
    build_dir = _build_dir(tmp_path, f"space://steps/{_TOY_ACCURACY}")

    errors = _validate(tmp_path, build_dir, space_dir, catalogue_space_steps="allow")

    assert not any("space steps are turned off" in error for error in errors)


# -- lineage: the resolution field --------------------------------------------


def _recorded_metadata(targetstep) -> Dict[str, dict]:
    """The step metadata _record_catalogue_lineage dispatches for ``targetstep``."""
    events = []
    run = SimpleNamespace(
        get_runmetadata=lambda: SimpleNamespace(targetsteprun_id="tsr"),
        dispatch_event=events.append,
    )
    TargetStepRun._record_catalogue_lineage(run, targetstep)
    return {
        event.payload.metadata_key: json.loads(event.payload.metadata_value)
        for event in events
    }


def test_a_catalogue_step_records_resolution_catalogue(tmp_path):
    """A catalogue step's lineage record carries resolution: catalogue."""
    cat = _make_catalogue(tmp_path / "cat", "acme-eval")
    settings = GBServerDeploymentSettings(
        catalogues_enabled=True,
        development_server=True,
        catalogue_store_dir=str(tmp_path / "store"),
    )
    pool = CataloguePool(
        parse_catalogue_entries([{"name": "acme", "uri": cat.resolve().as_uri()}]),
        CatalogueResolver(settings),
    )
    hit = pool.lookup("s")
    assert hit is not None
    lineage = hit.lineage()
    assert lineage["resolution"] == "catalogue"
    # the record rides the catalogue metadata key, and only that key
    metadata = _recorded_metadata(
        SimpleNamespace(catalogue_lineage=lineage, step_resolution=None)
    )
    assert set(metadata) == {"catalogue"}
    assert metadata["catalogue"]["resolution"] == "catalogue"


def test_a_space_step_records_resolution_space():
    """A space step records resolution: space with verified: false."""
    metadata = _recorded_metadata(
        SimpleNamespace(catalogue_lineage=None, step_resolution="space")
    )
    assert metadata == {"resolution": {"resolution": "space", "verified": False}}


def test_a_file_step_records_resolution_file():
    """A file step records resolution: file with verified: false."""
    metadata = _recorded_metadata(
        SimpleNamespace(catalogue_lineage=None, step_resolution="file")
    )
    assert metadata == {"resolution": {"resolution": "file", "verified": False}}


def test_a_builtin_step_records_resolution_builtin():
    """A builtin step records resolution: builtin."""
    metadata = _recorded_metadata(
        SimpleNamespace(catalogue_lineage=None, step_resolution="builtin")
    )
    assert metadata == {"resolution": {"resolution": "builtin"}}


def test_a_step_without_a_resolution_records_nothing():
    """A step that resolved before the field existed records nothing."""
    assert _recorded_metadata(SimpleNamespace(catalogue_lineage=None)) == {}


def test_step_resolution_classifies_a_step_reference(tmp_path):
    """_step_resolution tells a builtin, a space step and a file step apart."""
    assert (
        _step_resolution(
            "space://steps/bash",
            _file_uri(CODE_GBSERVER_BUILTINS_DIR / "steps" / "bash"),
        )
        == "builtin"
    )
    assert _step_resolution("space://steps/s", _file_uri(tmp_path)) == "space"
    assert _step_resolution("gb://steps/s", _file_uri(tmp_path)) == "space"
    assert _step_resolution(tmp_path.resolve().as_uri(), _file_uri(tmp_path)) == "file"
