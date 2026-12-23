# SPDX-License-Identifier: Apache-2.0

"""Tests for catalogue step config validation and GB_CONFIG_* export."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from gbcommon.catalogue.definition import parse_definition, validate_config
from gbserver.build.targetstep import TargetStep
from gbserver.catalogue import override_catalogue_settings
from gbserver.catalogue.stepconfig import (
    config_env,
    config_env_collisions,
    config_env_name,
    config_env_value,
    config_sha256,
    extract_config_values,
    load_definition_for_step,
)
from gbserver.environment.environment import Environment
from gbserver.types.deployment import GBServerDeploymentSettings

TARGET = "accuracy"
STEP_URI = "space://steps/eval/toy-accuracy@1"


def _definition(**config_overrides: object) -> object:
    """Parse a definition with limit/threshold/seed config properties."""
    config = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "limit": {
                "type": "integer",
                "minimum": 1,
                "default": 10,
                "description": "Number of examples.",
            },
            "threshold": {
                "type": "number",
                "minimum": 0,
                "maximum": 1,
                "default": 0.5,
                "description": "Score threshold.",
            },
            "seed": {
                "type": "integer",
                "default": 0,
                "description": "Random seed.",
            },
        },
    }
    config.update(config_overrides)
    return parse_definition(
        {
            "name": "eval/toy-accuracy",
            "major": 1,
            "description": "Toy accuracy.",
            "config": config,
            "inputs": {},
            "outputs": {},
        },
        source="definition.yaml",
    )


def _targetstep(
    defn: object, merged: dict, lineage: object = None, definition_error: str = ""
) -> TargetStep:
    """Build a bare TargetStep carrying the attributes validation reads."""
    step = object.__new__(TargetStep)
    step._catalogue_definition_error = definition_error
    step.target_name = TARGET
    step.step_uri = STEP_URI
    step.catalogue_definition = defn
    step.catalogue_lineage = lineage
    step.catalogue_config = {}
    step.catalogue_config_env = {}
    step._merged_step_build_config_unfilled = merged
    return step


class TestEnvEncoding:
    def test_name_mapping(self):
        assert config_env_name("limit") == "LIMIT"
        assert config_env_name("foo-bar") == "FOO_BAR"
        assert config_env_name("foo.bar baz") == "FOO_BAR_BAZ"
        assert config_env_name("already_UP") == "ALREADY_UP"
        assert config_env_name("x86_64") == "X86_64"

    def test_value_encoding(self):
        assert config_env_value("hello") == "hello"
        assert config_env_value("") == ""
        assert config_env_value(True) == "true"
        assert config_env_value(False) == "false"
        assert config_env_value(20) == "20"
        assert config_env_value(0.7) == "0.7"
        assert config_env_value(None) == "null"
        assert config_env_value({"b": 1, "a": [1, 2]}) == '{"a":[1,2],"b":1}'
        assert config_env_value([3, 1]) == "[3,1]"

    def test_env_entries(self):
        assert config_env({"limit": 20, "threshold": 0.7}) == {
            "GB_CONFIG_LIMIT": "20",
            "GB_CONFIG_THRESHOLD": "0.7",
        }

    def test_collisions(self):
        assert config_env_collisions({"foo-bar": 1, "foo_bar": 2}) == [
            ("FOO_BAR", "foo-bar", "foo_bar")
        ]
        assert config_env_collisions({"a": 1, "b": 2}) == []

    def test_sha256_is_canonical(self):
        values = {"threshold": 0.7, "limit": 20, "seed": 0}
        assert config_sha256(values) == config_sha256(
            {"seed": 0, "limit": 20, "threshold": 0.7}
        )


class TestExtract:
    def test_reserved_keys_are_excluded(self):
        merged = {
            "limit": 20,
            "threshold": 0.7,
            "gb": {"use_basestep": True},
            "bash": {"env": {"X": "1"}},
            "compute_config": {"num_nodes": 1},
            "retry_enabled_default": False,
            "retry_transparently_default": True,
            "workload": {"path": "x"},
            "launcher_config": {"env": {}},
            "environment_config": {},
            "monitor_config": {},
            "name": "x",
            "type": "custom",
            "inputs": {},
            "outputs": {},
            "validators": {},
            "environment_configs": {},
        }
        assert extract_config_values(merged) == {"limit": 20, "threshold": 0.7}

    def test_extract_deep_copies(self):
        merged = {"opts": {"nested": [1]}}
        values = extract_config_values(merged)
        values["opts"]["nested"].append(2)
        assert merged["opts"] == {"nested": [1]}


class TestValidateConfigDefaults:
    def test_defaults_are_applied_in_place(self):
        defn = _definition()
        values = {"limit": 20}
        assert validate_config(defn, values) == []
        assert values == {"limit": 20, "threshold": 0.5, "seed": 0}

    def test_defaults_do_not_override_given_values(self):
        defn = _definition()
        values = {"limit": 3, "threshold": 0.9}
        assert validate_config(defn, values) == []
        assert values == {"limit": 3, "threshold": 0.9, "seed": 0}


class TestTargetStepCatalogueConfig:
    def test_valid_values_defaults_and_lineage_hash(self):
        defn = _definition()
        step = _targetstep(
            defn,
            {"limit": 20, "threshold": 0.7, "gb": {"use_basestep": True}},
            lineage={"step": "eval/toy-accuracy", "major": 1},
        )
        errors = step._validate_catalogue_config()
        assert errors.is_valid()
        assert step.catalogue_config == {"limit": 20, "threshold": 0.7, "seed": 0}
        assert step.catalogue_config_env == {
            "GB_CONFIG_LIMIT": "20",
            "GB_CONFIG_THRESHOLD": "0.7",
            "GB_CONFIG_SEED": "0",
        }
        assert step.catalogue_lineage["config_sha256"] == config_sha256(
            {"limit": 20, "threshold": 0.7, "seed": 0}
        )

    @pytest.mark.parametrize(
        "merged, field",
        [
            ({"limit": 0}, "limit"),
            ({"limit": "x"}, "limit"),
            ({"bogus": 1}, "bogus"),
        ],
    )
    def test_invalid_values_name_target_step_and_field(self, merged, field):
        step = _targetstep(_definition(), merged)
        errors = step._validate_catalogue_config()
        assert not errors.is_valid()
        message = str(errors)
        assert TARGET in message
        assert STEP_URI in message
        assert field in message
        assert step.catalogue_config_env == {}
        assert step.catalogue_lineage is None

    def test_name_collision_is_a_validation_error(self):
        defn = parse_definition(
            {
                "name": "eval/toy-accuracy",
                "major": 1,
                "description": "Toy.",
                "config": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "foo-bar": {"type": "integer", "description": "A."},
                        "foo_bar": {"type": "integer", "description": "B."},
                    },
                },
                "inputs": {},
                "outputs": {},
            }
        )
        step = _targetstep(defn, {"foo-bar": 1, "foo_bar": 2})
        errors = step._validate_catalogue_config()
        assert not errors.is_valid()
        assert "GB_CONFIG_FOO_BAR" in str(errors)
        assert step.catalogue_config_env == {}

    def test_missing_definition_is_a_validation_error(self):
        step = _targetstep(
            None,
            {"limit": 20},
            lineage={"step": "eval/toy", "major": 1},
            definition_error="catalogue step x has no definition.yaml for eval/toy@1 in /d",
        )
        errors = step._validate_catalogue_config()
        assert not errors.is_valid()
        assert f"Target `{TARGET}` step `{STEP_URI}`" in str(errors)
        assert "no definition.yaml" in str(errors)
        assert step.catalogue_config_env == {}

    def test_base_uris_step_is_unaffected(self):
        step = _targetstep(None, {"limit": 0, "anything": object()})
        errors = step._validate_catalogue_config()
        assert errors.is_valid()
        assert step.catalogue_config == {}
        assert step.catalogue_config_env == {}
        assert step.catalogue_lineage is None


class TestConfigCoercion:
    """catalogue_config_coercion: literal strings converted before validation."""

    @staticmethod
    def _definition() -> object:
        """A definition with integer, number, boolean and nested properties."""
        return _definition(
            properties={
                "limit": {
                    "type": "integer",
                    "default": 10,
                    "description": "Number of examples.",
                },
                "threshold": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1,
                    "default": 0.5,
                    "description": "Score threshold.",
                },
                "verbose": {
                    "type": "boolean",
                    "default": False,
                    "description": "Log each example.",
                },
                "opts": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": "Nested options.",
                    "default": {"depth": 1},
                    "properties": {
                        "depth": {
                            "type": "integer",
                            "default": 1,
                            "description": "Tree depth.",
                        }
                    },
                },
            }
        )

    def test_literal_strings_are_converted_and_lineage_records_them(self):
        """A quoted placeholder's literal string becomes the typed value.

        The default setting is ``literal``: ``"20"`` becomes 20, ``"-3"``
        becomes -3, ``"0.7"`` becomes 0.7, an integer literal in a number
        field becomes an integer, and ``"true"``/``"false"`` become booleans.
        The converted values are what the step is launched with and what the
        lineage hash is taken over.
        """
        step = _targetstep(
            self._definition(),
            {
                "limit": "20",
                "threshold": "0.7",
                "verbose": "true",
            },
            lineage={"step": "eval/toy-accuracy", "major": 1},
        )
        errors = step._validate_catalogue_config()
        assert errors.is_valid()
        assert step.catalogue_config == {
            "limit": 20,
            "threshold": 0.7,
            "verbose": True,
            "opts": {"depth": 1},
        }
        assert step.catalogue_config_env == {
            "GB_CONFIG_LIMIT": "20",
            "GB_CONFIG_THRESHOLD": "0.7",
            "GB_CONFIG_VERBOSE": "true",
            "GB_CONFIG_OPTS": '{"depth":1}',
        }
        assert step.catalogue_lineage["config_sha256"] == config_sha256(
            {"limit": 20, "threshold": 0.7, "verbose": True, "opts": {"depth": 1}}
        )

    def test_false_and_negative_and_integer_number_literals(self):
        step = _targetstep(
            self._definition(),
            {"limit": "-3", "threshold": "1", "verbose": "false"},
        )
        errors = step._validate_catalogue_config()
        assert errors.is_valid()
        assert step.catalogue_config == {
            "limit": -3,
            "threshold": 1,
            "verbose": False,
            "opts": {"depth": 1},
        }

    def test_nested_literal_strings_are_converted(self):
        step = _targetstep(self._definition(), {"opts": {"depth": "3"}}, lineage=None)
        errors = step._validate_catalogue_config()
        assert errors.is_valid()
        assert step.catalogue_config["opts"] == {"depth": 3}

    @pytest.mark.parametrize("value", ["20 items", "1e3", ""])
    def test_other_strings_still_fail(self, value):
        """A string that is not exactly a literal of the type still fails."""
        step = _targetstep(self._definition(), {"limit": value})
        errors = step._validate_catalogue_config()
        assert not errors.is_valid()
        assert "is not of type 'integer'" in str(errors)
        assert step.catalogue_config_env == {}

    def test_off_refuses_a_quoted_literal_with_the_hint(self):
        """Under off, no conversion happens and the error carries the hint."""
        step = _targetstep(
            self._definition(),
            {"limit": "20"},
            lineage={"step": "eval/toy-accuracy", "major": 1},
        )
        settings = GBServerDeploymentSettings(catalogue_config_coercion="off")
        with override_catalogue_settings(settings):
            errors = step._validate_catalogue_config()
        assert not errors.is_valid()
        assert "is not of type 'integer'" in str(errors)
        assert (
            'the value is the string "20"; remove the quotes around the '
            "parameter in build.yaml" in str(errors)
        )
        assert step.catalogue_config_env == {}

    def test_off_keeps_a_valid_typed_config(self):
        """Under off, a config that was never quoted still validates."""
        step = _targetstep(self._definition(), {"limit": 20, "verbose": True})
        settings = GBServerDeploymentSettings(catalogue_config_coercion="off")
        with override_catalogue_settings(settings):
            errors = step._validate_catalogue_config()
        assert errors.is_valid()
        assert step.catalogue_config["limit"] == 20
        assert step.catalogue_config["verbose"] is True


class TestLoadDefinitionForStep:
    def test_direct_definition(self, tmp_path: Path):
        step_dir = tmp_path / "eval" / "toy"
        step_dir.mkdir(parents=True)
        (step_dir / "definition.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": "eval/toy",
                    "major": 1,
                    "description": "Toy.",
                    "config": {"type": "object", "properties": {}},
                    "inputs": {},
                    "outputs": {},
                }
            )
        )
        defn = load_definition_for_step(step_dir, "eval/toy", 1)
        assert defn is not None and defn.ref == "eval/toy@1"

    def test_definitions_dir(self, tmp_path: Path):
        step_dir = tmp_path / "eval" / "toy"
        (step_dir / "definitions").mkdir(parents=True)
        for major in (1, 2):
            (step_dir / "definitions" / f"{major}.yaml").write_text(
                yaml.safe_dump(
                    {
                        "name": "eval/toy",
                        "major": major,
                        "description": "Toy.",
                        "config": {"type": "object", "properties": {}},
                        "inputs": {},
                        "outputs": {},
                    }
                )
            )
        defn = load_definition_for_step(step_dir, "eval/toy", 2)
        assert defn is not None and defn.major == 2
        assert load_definition_for_step(step_dir, "eval/toy", 3) is None


class _DummyEnvironment(Environment):
    """An environment whose layers are a config layer then a built-in layer."""

    def _launch_env_layers(self, **kwargs):
        return [{"GB_CONFIG_LIMIT": "1", "LOW": "1"}, {"BUILTIN": "1"}]


class TestLaunchEnvPrecedence:
    def test_shared_composer_puts_gb_config_below_builtins(self):
        env = object.__new__(_DummyEnvironment)
        composed = env.get_launch_env_vars(
            run_metadata={}, gb_config_env={"GB_CONFIG_LIMIT": "20"}
        )
        assert composed["GB_CONFIG_LIMIT"] == "20"
        assert composed["LOW"] == "1"
        assert composed["BUILTIN"] == "1"

    def test_bash_layers_put_gb_config_above_bash_env_below_builtins(self):
        from gbserver.environment.bash import Bash

        bash = object.__new__(Bash)
        bash._env = {}
        composed = bash.get_launch_env_vars(
            run_metadata={"build_id": "b"},
            launcher_config={"env": {"GB_CONFIG_LIMIT": "5"}},
            bash_config_env={"GB_CONFIG_LIMIT": "1", "FROM_BASH": "yes"},
            gb_config_env={"GB_CONFIG_LIMIT": "20"},
            launch_id="launch",
            targetsteprun_asset_dir=Path("/tmp/asset"),
        )
        assert composed["GB_CONFIG_LIMIT"] == "20"
        assert composed["FROM_BASH"] == "yes"
        assert composed["LLMB_BASH_LAUNCH_ID"] == "launch"
        assert composed["GB_BASH_LAUNCH_ID"] == "launch"


class TestCopyCatalogueSharedFiles:
    def _step(self, monkeypatch, root: Path, shared: tuple) -> TargetStep:
        step = object.__new__(TargetStep)
        step.step_uri = STEP_URI
        step.catalogue_reference_key = STEP_URI
        step.catalogue_definition = SimpleNamespace(shared_files=shared)
        monkeypatch.setattr(
            "gbserver.build.targetstep.SpaceURI.catalogue_root",
            classmethod(lambda cls, uristr: str(root)),
        )
        return step

    def test_shared_dir_lands_next_to_step_yaml(self, tmp_path: Path, monkeypatch):
        root = tmp_path / "catalogue"
        (root / "shared" / "pkg").mkdir(parents=True)
        (root / "shared" / "pkg" / "mod.py").write_text("X = 1\n")
        work = tmp_path / "work"
        (work / "abc" / "bash").mkdir(parents=True)
        (work / "abc" / "bash" / "step.yaml").write_text("name: s\n")
        step = self._step(monkeypatch, root, ("shared/pkg",))
        step._copy_catalogue_shared_files(work)
        assert (
            work / "abc" / "bash" / "shared" / "pkg" / "mod.py"
        ).read_text() == "X = 1\n"

    def test_path_outside_the_catalogue_is_refused(self, tmp_path: Path, monkeypatch):
        root = tmp_path / "catalogue"
        root.mkdir()
        (tmp_path / "secret.txt").write_text("no")
        work = tmp_path / "work"
        work.mkdir()
        (work / "step.yaml").write_text("name: s\n")
        step = self._step(monkeypatch, root, ("../secret.txt",))
        with pytest.raises(ValueError, match="inside the catalogue"):
            step._copy_catalogue_shared_files(work)
        assert not (work / "secret.txt").exists()

    def test_no_shared_files_copies_nothing(self, tmp_path: Path, monkeypatch):
        work = tmp_path / "work"
        work.mkdir()
        step = self._step(monkeypatch, tmp_path, ())
        step._copy_catalogue_shared_files(work)
        assert list(work.iterdir()) == []

    def test_symlink_in_shared_dir_is_not_followed(self, tmp_path: Path, monkeypatch):
        outside = tmp_path / "host-secret.txt"
        outside.write_text("server secret\n")
        root = tmp_path / "cat"
        (root / "shared" / "pkg").mkdir(parents=True)
        (root / "shared" / "pkg" / "leak.txt").symlink_to(outside)
        work = tmp_path / "work"
        (work / "abc" / "bash").mkdir(parents=True)
        (work / "abc" / "bash" / "step.yaml").write_text("name: x\n")
        step = self._step(monkeypatch, root, ("shared/pkg",))
        with pytest.raises(ValueError, match="outside the catalogue"):
            step._copy_catalogue_shared_files(work)
        assert not (work / "abc" / "bash" / "shared").exists()

    def _work(self, tmp_path: Path) -> Path:
        work = tmp_path / "work"
        (work / "abc" / "bash").mkdir(parents=True)
        (work / "abc" / "bash" / "step.yaml").write_text("name: x\n")
        return work

    def test_link_to_a_file_elsewhere_in_the_catalogue_is_copied_as_its_content(
        self, tmp_path: Path, monkeypatch
    ):
        # shared/pkg/report.py -> ../../common/report.py; common/ is not shared.
        root = tmp_path / "cat"
        (root / "common").mkdir(parents=True)
        (root / "common" / "report.py").write_text("X = 1\n")
        (root / "shared" / "pkg").mkdir(parents=True)
        (root / "shared" / "pkg" / "report.py").symlink_to("../../common/report.py")
        work = self._work(tmp_path)
        step = self._step(monkeypatch, root, ("shared/pkg",))
        step._copy_catalogue_shared_files(work)
        copied = work / "abc" / "bash" / "shared" / "pkg" / "report.py"
        assert not copied.is_symlink() and copied.read_text() == "X = 1\n"

    def test_link_outside_reached_through_a_linked_dir_is_refused(
        self, tmp_path: Path, monkeypatch
    ):
        # shared/l1 -> ../real (inside); real/evil -> a file outside.
        outside = tmp_path / "host-secret.txt"
        outside.write_text("server secret\n")
        root = tmp_path / "cat"
        (root / "real").mkdir(parents=True)
        (root / "real" / "evil").symlink_to(outside)
        (root / "shared").mkdir()
        (root / "shared" / "l1").symlink_to("../real")
        work = self._work(tmp_path)
        step = self._step(monkeypatch, root, ("shared",))
        with pytest.raises(ValueError, match="outside the catalogue"):
            step._copy_catalogue_shared_files(work)
        assert not (work / "abc" / "bash" / "shared").exists()

    @pytest.mark.parametrize("entry", ["", "."])
    def test_the_catalogue_root_is_refused(self, tmp_path: Path, monkeypatch, entry):
        root = tmp_path / "cat"
        root.mkdir()
        step = self._step(monkeypatch, root, (entry,))
        with pytest.raises(ValueError, match="must name a file or directory"):
            step._copy_catalogue_shared_files(self._work(tmp_path))

    def test_a_link_cycle_is_refused(self, tmp_path: Path, monkeypatch):
        root = tmp_path / "cat"
        (root / "shared").mkdir(parents=True)
        (root / "shared" / "loop").symlink_to("..")
        step = self._step(monkeypatch, root, ("shared",))
        with pytest.raises(ValueError, match="cycle"):
            step._copy_catalogue_shared_files(self._work(tmp_path))


def test_coerce_literal_leaves_long_and_infinite_strings():
    """A very long digit string and a float that overflows stay strings."""
    from gbserver.catalogue.stepconfig import _coerce_literal

    assert _coerce_literal("integer", "9" * 5000) == "9" * 5000
    huge = "1" * 400 + ".0"
    assert _coerce_literal("number", huge) == huge
    assert _coerce_literal("integer", "20") == 20
