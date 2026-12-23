#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The ``step_sources`` policy: where a build's steps may come from (FB-1).

The system policy defaults to ``any`` on a development, standalone or
local deployment and ``channels-only`` otherwise; a space may narrow it to
``channels-only``, never widen it.  Under ``channels-only`` a step URI
that is neither a channel reference nor a builtin step is refused at build
validation, naming the URI and the policy.
"""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import yaml
from git import Repo

from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.build.build import Build
from gbserver.build.space import Space
from gbserver.build.targetsteprun import TargetStepRun
from gbserver.catalogue import override_catalogue_settings
from gbserver.catalogue.step_sources import (
    ANY,
    CHANNELS_ONLY,
    current_step_sources,
    set_space_step_sources,
    space_step_sources,
    system_step_sources,
)
from gbserver.types.buildconfig import step_sources_refusal
from gbserver.types.constants import (
    CODE_GBSERVER_BUILTINS_DIR,
    CODE_GBSERVER_BUILTINS_STEPS_GBSTEP_URI,
)
from gbserver.types.deployment import GBServerDeploymentSettings

pytestmark = pytest.mark.standalone


@pytest.fixture(autouse=True)
def _reset_space_uri():
    yield
    SpaceURI.set_baseuris(["file:"], {})


def _settings(**values) -> GBServerDeploymentSettings:
    return GBServerDeploymentSettings(**values)


# -- the system policy's defaults ---------------------------------------------


def test_the_default_is_any_for_a_standalone_deployment():
    """A standalone (local) deployment defaults to any."""
    with override_catalogue_settings(_settings()):
        assert system_step_sources() == ANY


def test_the_default_is_channels_only_for_a_shared_deployment():
    """A shared deployment that names nothing else defaults to channels-only."""
    settings = _settings(mode="shared", deployment_name="prod")
    with override_catalogue_settings(settings):
        assert system_step_sources() == CHANNELS_ONLY


def test_the_default_is_any_for_a_development_deployment():
    """A shared server whose deployment name is a development one defaults to any."""
    settings = _settings(mode="shared", deployment_name="DEV")
    with override_catalogue_settings(settings):
        assert system_step_sources() == ANY


def test_an_explicit_setting_overrides_the_default():
    """The setting wins over the deployment-derived default, both ways."""
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        assert system_step_sources() == CHANNELS_ONLY
    settings = _settings(mode="shared", deployment_name="prod", step_sources=ANY)
    with override_catalogue_settings(settings):
        assert system_step_sources() == ANY


# -- a space's setting: narrowing, never widening -----------------------------


def test_a_space_may_narrow_any_to_channels_only():
    """Under an any system, a space may set channels-only."""
    with override_catalogue_settings(_settings()):
        assert space_step_sources(CHANNELS_ONLY) == CHANNELS_ONLY


def test_a_space_without_a_setting_inherits_the_system_policy():
    """An unset space setting inherits: any under any, channels-only under it."""
    with override_catalogue_settings(_settings()):
        assert space_step_sources(None) == ANY
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        assert space_step_sources(None) == CHANNELS_ONLY


def test_a_space_cannot_widen_channels_only():
    """A space setting any under a channels-only system is refused."""
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        with pytest.raises(ValueError, match="widens this server's"):
            space_step_sources(ANY)


def test_an_unknown_space_value_is_refused():
    """A space setting must be one of the two values."""
    with override_catalogue_settings(_settings()):
        with pytest.raises(ValueError, match="step_sources must be one of"):
            space_step_sources("git-and-anything")


def test_the_space_override_is_the_policy_in_force():
    """current_step_sources reads the space's override, else the system's."""
    with override_catalogue_settings(_settings()):
        set_space_step_sources(CHANNELS_ONLY)
        assert current_step_sources() == CHANNELS_ONLY
        set_space_step_sources(None)
        assert current_step_sources() == ANY


# -- the refusal: what channels-only admits -----------------------------------


def _file_uri(path: Path):
    return URI.get_uri(path.resolve().as_uri())


def test_channels_only_refuses_a_git_step_uri():
    """A direct git URI is refused, naming the URI and the policy."""
    uri = "git+https://github.com/acme/eval-steps.git#subdirectory=eval/score"
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        refusal = step_sources_refusal(uri)
    assert refusal is not None
    assert uri in refusal
    assert "channels-only" in refusal
    assert "channel reference" in refusal


def test_channels_only_refuses_a_file_step_uri(tmp_path):
    """A file:// step outside the builtins is refused."""
    uri = (tmp_path / "mystep").as_uri()
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        refusal = step_sources_refusal(uri)
    assert refusal is not None
    assert uri in refusal
    assert "channels-only" in refusal


def test_channels_only_allows_the_builtin_file_step_uri():
    """The default gbstep URI (a file:// URI under the builtins) is allowed."""
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        assert step_sources_refusal(CODE_GBSERVER_BUILTINS_STEPS_GBSTEP_URI) is None


def test_channels_only_refuses_an_unqualified_space_step(tmp_path):
    """An unqualified space step that is not a builtin is refused once resolved."""
    resolved = _file_uri(tmp_path)  # a base_uris step, not a builtin
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        refusal = step_sources_refusal("space://steps/eval/toy-accuracy@1", resolved)
    assert refusal is not None
    assert "space://steps/eval/toy-accuracy@1" in refusal
    assert "channels-only" in refusal


def test_channels_only_allows_a_builtin_space_step():
    """A builtin step (bash) is allowed, referenced unqualified."""
    resolved = _file_uri(CODE_GBSERVER_BUILTINS_DIR / "steps" / "bash")
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        assert step_sources_refusal("space://steps/bash", resolved) is None


def test_channels_only_allows_channel_references():
    """A qualified reference — any channel, the gb channel included — is allowed."""
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        assert step_sources_refusal("space://steps/acme:s@1") is None
        assert step_sources_refusal("space://steps/gb:command@1") is None


def test_channels_only_defers_an_unqualified_space_step_to_resolution():
    """Without the resolved URI, an unqualified space step is the caller's call."""
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        assert step_sources_refusal("space://steps/s") is None


def test_any_allows_every_step_source(tmp_path):
    """Under any, no step URI is refused by the policy."""
    with override_catalogue_settings(_settings()):
        assert step_sources_refusal("git+https://github.com/acme/s.git") is None
        assert step_sources_refusal(tmp_path.as_uri()) is None
        assert step_sources_refusal("space://steps/s", _file_uri(tmp_path)) is None


# -- build validation under channels-only -------------------------------------


#: The demo toy step, a complete custom step for the Bash env class.
_TOY_ACCURACY = "eval/toy-accuracy"
_REPO = Path(__file__).resolve().parents[3]
_DEMO_STEPS = _REPO / "demo" / "catalogue" / "repos" / "acme-eval-steps"


def _base(tmp_path: Path) -> Path:
    """A base_uris directory holding the demo toy step as a space step."""
    base = tmp_path / "base"
    (base / "steps").mkdir(parents=True)
    shutil.copytree(_DEMO_STEPS / _TOY_ACCURACY, base / "steps" / _TOY_ACCURACY)
    return base


def _space_dir(tmp_path: Path, base: Path, step_sources: str = None) -> Path:
    """A space whose base_uris hold ``base``, optionally narrowing the policy."""
    space_dir = tmp_path / "space"
    space_dir.mkdir()
    space = {
        "name": "step-sources-test",
        "secret_manager": {"type": "local", "config": {}},
        "base_uris": [base.resolve().as_uri()],
    }
    if step_sources is not None:
        space["step_sources"] = step_sources
    (space_dir / "space.yaml").write_text(yaml.safe_dump(space))
    return space_dir


def _build_dir(tmp_path: Path, step_uri: str, config: dict = None) -> Path:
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
                    "name": "step-sources-build",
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


def _validate(tmp_path: Path, build_dir: Path, space_dir: Path, **settings):
    """Create and validate a build against ``space_dir``; return its errors."""
    with override_catalogue_settings(_settings(**settings)):
        try:
            build = Build(
                build_dir=build_dir,
                space=Space(space_dir.resolve().as_uri()),
                workspace_dir=tmp_path / "ws",
            )
        except ValueError as exc:
            # A refusal can surface while the build is created; the message
            # it names may sit anywhere down the wrapped cause chain.
            messages = []
            current = exc
            while current is not None:
                messages.append(str(current))
                current = current.__cause__
            return messages
        errors = build.validate()
    return [str(error.error) for error in errors.errors]


def _channels_only_error(step_uri: str) -> str:
    """The refusal message build validation reports for ``step_uri``."""
    return (
        f"step_uri '{step_uri}': refused by the step_sources policy " "(channels-only)"
    )


def test_validation_refuses_an_unqualified_space_step(tmp_path, monkeypatch):
    """Under channels-only, a build using an unqualified non-builtin step is invalid."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = _base(tmp_path)
    space_dir = _space_dir(tmp_path, base)
    build_dir = _build_dir(tmp_path, f"space://steps/{_TOY_ACCURACY}")

    errors = _validate(tmp_path, build_dir, space_dir, step_sources=CHANNELS_ONLY)

    assert any(
        _channels_only_error(f"space://steps/{_TOY_ACCURACY}") in error
        for error in errors
    ), errors


def test_validation_refuses_a_git_step_uri(tmp_path, monkeypatch):
    """Under channels-only, a usable direct git step URI is still refused.

    The clone is stubbed to serve the demo toy step, so the step would
    assimilate fine without the policy: the refusal comes from the
    channels-only check, not from a fetch failure, and names the URI.
    """
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = tmp_path / "base"
    base.mkdir()
    space_dir = _space_dir(tmp_path, base)
    uri = "git+https://github.com/acme/eval-steps.git"
    build_dir = _build_dir(tmp_path, uri)

    def fake_clone(url, path, **kwargs):
        shutil.copytree(_DEMO_STEPS / _TOY_ACCURACY, path, dirs_exist_ok=True)
        return "repo"

    with mock.patch.object(Repo, "clone_from", side_effect=fake_clone):
        errors = _validate(tmp_path, build_dir, space_dir, step_sources=CHANNELS_ONLY)

    assert any(_channels_only_error(uri) in error for error in errors), errors


def test_a_refused_git_step_uri_is_not_fetched_and_runs_no_validator(
    tmp_path, monkeypatch
):
    """A step the policy refuses is refused before its code can run (U-1).

    The unresolved step_sources check runs over the parsed build config,
    before any target step is created: a git step URI under channels-only
    is refused without the server cloning the step, and the step's
    validators (whose code a submitted step.yaml chooses) never run.
    """
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = tmp_path / "base"
    base.mkdir()
    space_dir = _space_dir(tmp_path, base)
    uri = "git+https://github.com/acme/eval-steps.git"
    build_dir = _build_dir(tmp_path, uri)

    clones: list[str] = []
    validators: list[str] = []

    def fake_clone(url, path, **kwargs):
        clones.append(str(url))
        shutil.copytree(_DEMO_STEPS / _TOY_ACCURACY, path, dirs_exist_ok=True)
        return "repo"

    from gbserver.validators.validator import GBValidator

    def fake_validator(validator_config=None, context=None):
        validators.append(validator_config)
        return mock.Mock()

    with (
        mock.patch.object(Repo, "clone_from", side_effect=fake_clone),
        mock.patch.object(GBValidator, "get_validator", side_effect=fake_validator),
    ):
        errors = _validate(tmp_path, build_dir, space_dir, step_sources=CHANNELS_ONLY)

    assert any(_channels_only_error(uri) in error for error in errors), errors
    assert clones == [], "a refused step must not be fetched"
    assert validators == [], "a refused step's validators must not run"


def test_channels_only_resolves_an_unqualified_step_from_the_builtins_only(
    tmp_path, monkeypatch
):
    """Under channels-only, an unqualified name resolves from the builtins (U-12).

    A space whose base_uris hold a copy of a builtin step name does not
    shadow the builtin: the resolver serves unqualified step names from
    the builtins only under the policy, so an implicit pull or push step
    resolves the builtin the server ships, never a copy the space lists.
    """
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = tmp_path / "base"
    (base / "steps").mkdir(parents=True)
    # A space copy of a builtin step name: not a builtin, and not a channel.
    shutil.copytree(
        _REPO / "src" / "gbserver" / "builtins" / "steps" / "bash" / "command",
        base / "steps" / "command",
    )
    space_dir = _space_dir(tmp_path, base)
    build_dir = _build_dir(
        tmp_path,
        "space://steps/command",
        config={"command_config": {"command": "echo hi"}},
    )

    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        build = Build(
            build_dir=build_dir,
            space=Space(space_dir.resolve().as_uri()),
            workspace_dir=tmp_path / "ws",
        )

    targetstep = build.targets["t"].targetsteps[0]
    assert targetstep.step_resolution == "builtin", (
        "the builtin must serve the step, not the space's copy: "
        f"{targetstep.step_resolution}"
    )


def test_validation_refuses_a_file_step_uri(tmp_path, monkeypatch):
    """Under channels-only, a file:// step outside the builtins is refused."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = tmp_path / "base"
    base.mkdir()
    space_dir = _space_dir(tmp_path, base)
    step_dir = tmp_path / "step"
    shutil.copytree(_DEMO_STEPS / _TOY_ACCURACY, step_dir)
    uri = step_dir.resolve().as_uri()
    build_dir = _build_dir(tmp_path, uri)

    errors = _validate(tmp_path, build_dir, space_dir, step_sources=CHANNELS_ONLY)

    assert any(_channels_only_error(uri) in error for error in errors), errors


def test_validation_allows_a_builtin_step_under_channels_only(tmp_path, monkeypatch):
    """A builtin step (command) is allowed under channels-only."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = tmp_path / "base"
    base.mkdir()  # no steps: command comes from the builtins
    space_dir = _space_dir(tmp_path, base)
    build_dir = _build_dir(
        tmp_path,
        "space://steps/command",
        config={"command_config": {"command": "echo hi"}},
    )

    errors = _validate(tmp_path, build_dir, space_dir, step_sources=CHANNELS_ONLY)

    assert not any("step_sources policy" in error for error in errors), errors


def test_validation_keeps_an_unqualified_space_step_under_any(tmp_path, monkeypatch):
    """The default policy keeps the space-steps path."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = _base(tmp_path)
    space_dir = _space_dir(tmp_path, base)
    build_dir = _build_dir(tmp_path, f"space://steps/{_TOY_ACCURACY}")

    errors = _validate(tmp_path, build_dir, space_dir)

    assert not any("step_sources policy" in error for error in errors), errors


def test_a_space_narrows_the_policy_at_load(tmp_path, monkeypatch):
    """A space.yaml step_sources: channels-only narrows an any system."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = _base(tmp_path)
    space_dir = _space_dir(tmp_path, base, step_sources=CHANNELS_ONLY)
    build_dir = _build_dir(tmp_path, f"space://steps/{_TOY_ACCURACY}")

    errors = _validate(tmp_path, build_dir, space_dir)

    assert any(
        _channels_only_error(f"space://steps/{_TOY_ACCURACY}") in error
        for error in errors
    ), errors


def test_a_space_widening_is_refused_at_load(tmp_path, monkeypatch):
    """A space setting any under a channels-only system fails at space load."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = tmp_path / "base"
    base.mkdir()
    space_dir = _space_dir(tmp_path, base, step_sources=ANY)
    build_dir = _build_dir(tmp_path, "space://steps/command")

    errors = _validate(tmp_path, build_dir, space_dir, step_sources=CHANNELS_ONLY)

    assert any(
        "step_sources" in error and "widens this server's" in error for error in errors
    ), errors


def test_a_space_without_the_setting_inherits_at_load(tmp_path, monkeypatch):
    """A space without the setting inherits the system policy in force."""
    monkeypatch.setenv("GBSERVER_MODE", "standalone")
    base = _base(tmp_path)
    space_dir = _space_dir(tmp_path, base)
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        Space(space_dir.resolve().as_uri())
        assert current_step_sources() == CHANNELS_ONLY
    # The override does not outlive the space (cleared with its base_uris).
    SpaceURI.set_baseuris(["file:"], {})
    with override_catalogue_settings(_settings()):
        assert current_step_sources() == ANY


# -- lineage: the policy in force ----------------------------------------------


def _recorded_metadata(targetstep) -> dict:
    """The step metadata TargetStepRun._record_catalogue_lineage dispatches."""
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


def test_the_resolution_record_carries_the_policy_in_force():
    """A step's resolution record names the policy that admitted it."""
    with override_catalogue_settings(_settings(step_sources=CHANNELS_ONLY)):
        metadata = _recorded_metadata(
            SimpleNamespace(catalogue_lineage=None, step_resolution="space")
        )
    assert metadata == {
        "resolution": {
            "resolution": "space",
            "verified": False,
            "step_sources": CHANNELS_ONLY,
        }
    }


# ── a file:// step behaves as its release will ───────────────────────────────


def _local_step(tmp_path: Path, config: dict):
    """``(build dir, space dir)`` of a build of the demo step in a clone."""
    shutil.copytree(_DEMO_STEPS, tmp_path / "clone")
    base = tmp_path / "base"
    base.mkdir()
    uri = (tmp_path / "clone" / _TOY_ACCURACY / "bash").resolve().as_uri()
    return _build_dir(tmp_path, uri, config), _space_dir(tmp_path, base)


def test_a_file_step_gets_its_shared_files_and_config(tmp_path):
    build_dir, space_dir = _local_step(tmp_path, {"limit": 100})
    with override_catalogue_settings(_settings()):
        build = Build(
            build_dir=build_dir,
            space=Space(space_dir.resolve().as_uri()),
            workspace_dir=tmp_path / "ws",
        )
        assert build.validate().errors == []
    step = build.targets["t"].targetsteps[0]

    assert step.catalogue_config_env["GB_CONFIG_LIMIT"] == "100"
    assert list(Path(step.dir).glob("**/shared/acme_eval/*.py"))
    # It is still a local step: no channel lineage.
    assert step.catalogue_lineage is None


def test_a_file_step_is_checked_against_its_definition(tmp_path):
    errors = _validate(tmp_path, *_local_step(tmp_path, {"limmit": 100}))

    assert any("unknown field `limmit`" in error for error in errors), errors


def test_a_file_step_away_from_its_repository_says_where_to_run_it(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    shutil.copytree(_DEMO_STEPS / _TOY_ACCURACY, tmp_path / "copied")
    uri = (tmp_path / "copied" / "bash").resolve().as_uri()
    errors = _validate(tmp_path, _build_dir(tmp_path, uri), _space_dir(tmp_path, base))
    assert any(f"run it from <repository>/{_TOY_ACCURACY}/bash" in e for e in errors)


def test_a_missing_step_directory_is_named(tmp_path: Path) -> None:
    """A ``file:`` step that does not exist says so."""
    from gbserver.build.step import Step

    missing = (tmp_path / "steps" / "score").as_uri()
    with pytest.raises(Exception, match="no step found at .*steps/score"):
        Step(missing)
