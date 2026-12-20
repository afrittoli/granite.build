#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for gbcommon.catalogue.definition."""

from pathlib import Path

import pytest
import yaml

from gbcommon.catalogue.definition import (
    IO_TYPES,
    DefinitionError,
    IOSpec,
    StepDefinition,
    load_definition,
    parse_definition,
    validate_config,
)
from gbserver.types.stepconfig import StepIOTypeEnum


def _prop(
    type_: str = "string", description: str = "A field.", **extra: object
) -> dict:
    """Build a config property schema with a description."""
    prop: dict = {"type": type_, "description": description}
    prop.update(extra)
    return prop


def _definition(**overrides: object) -> dict:
    """Build a valid definition mapping, with optional overrides."""
    data: dict = {
        "name": "eval/unitxt",
        "major": 1,
        "description": "Runs a unitxt evaluation of a model.",
        "config": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"limit": _prop("integer", "Instances per task.", default=0)},
        },
        "inputs": {
            "model": {"type": "model", "required": True, "description": "The model."}
        },
        "outputs": {
            "results": {"type": "dataset", "description": "unitxt output dir."}
        },
    }
    data.update(overrides)
    return data


def _parse(**overrides: object) -> StepDefinition:
    """Parse a definition mapping, with definition.yaml as the source."""
    return parse_definition(_definition(**overrides), source="definition.yaml")


def _nested_definition() -> StepDefinition:
    """Parse a definition with a nested config object."""
    return _parse(
        config={
            "type": "object",
            "properties": {
                "opts": {
                    "type": "object",
                    "description": "Nested options.",
                    "additionalProperties": False,
                    "properties": {"depth": _prop("integer", "Search depth.")},
                }
            },
        }
    )


def test_io_types_match_server():
    """IO_TYPES holds exactly the server's step I/O type values."""
    assert set(IO_TYPES) == {member.value for member in StepIOTypeEnum}


class TestParseDefinition:
    def test_full_example(self):
        defn = _parse()
        assert defn.name == "eval/unitxt"
        assert defn.major == 1
        assert defn.description == "Runs a unitxt evaluation of a model."
        assert defn.config["properties"]["limit"]["default"] == 0
        assert defn.inputs == {
            "model": IOSpec(type="model", required=True, description="The model.")
        }
        assert defn.outputs == {
            "results": IOSpec(
                type="dataset", required=False, description="unitxt output dir."
            )
        }

    def test_defaults(self):
        defn = parse_definition(
            {
                "name": "eval/unitxt",
                "major": 1,
                "description": "Runs a unitxt evaluation of a model.",
                "config": {"type": "object", "properties": {}},
            }
        )
        assert defn.deprecated is False
        assert defn.replaced_by is None
        assert defn.shared_files == ()
        assert defn.inputs == {}
        assert defn.outputs == {}

    def test_version(self):
        defn = _parse(version="1.2.3")
        assert defn.version == "1.2.3"

    def test_version_optional(self):
        assert _parse().version is None

    @pytest.mark.parametrize(
        "version", ["1.2", "1.2.3.4", "v1.2.3", "1.2.x", 1, True, None]
    )
    def test_invalid_version(self, version: object):
        with pytest.raises(DefinitionError, match="definition.yaml: version:"):
            _parse(version=version)

    @pytest.mark.parametrize("version", ["01.2.3", "1.02.3", "1.2.03"])
    def test_version_rejects_leading_zeros(self, version: str):
        # One spelling per version: an alias such as "01.2.3" must not
        # reach a release record as a string-distinct "1.2.3".
        with pytest.raises(DefinitionError, match="definition.yaml: version:"):
            _parse(version=version)

    def test_version_major_mismatch(self):
        with pytest.raises(DefinitionError) as excinfo:
            _parse(version="2.0.0")
        assert str(excinfo.value) == (
            "definition.yaml: version: major 2 differs from the major field 1"
        )

    def test_version_major_agrees(self):
        assert _parse(major=2, version="2.0.0").version == "2.0.0"

    def test_optional_fields(self):
        defn = _parse(
            deprecated=True,
            replaced_by="eval/unitxt@2",
            shared_files=["shared/foo.yaml"],
        )
        assert defn.deprecated is True
        assert defn.replaced_by == "eval/unitxt@2"
        assert defn.shared_files == ("shared/foo.yaml",)

    def test_ref(self):
        assert _parse().ref == "eval/unitxt@1"

    @pytest.mark.parametrize(
        "name", ["eval", "eval/unitxt", "a-b_c/9x/d", "0", "x-_-y"]
    )
    def test_valid_names(self, name: str):
        assert _parse(name=name).name == name

    @pytest.mark.parametrize(
        "name",
        [
            "",
            "Eval/unitxt",
            "eval//unitxt",
            "eval/",
            "/eval",
            "-eval",
            "ev al",
            "Eval",
            1,
            None,
        ],
    )
    def test_invalid_names(self, name: object):
        with pytest.raises(DefinitionError, match="definition.yaml: name:"):
            _parse(name=name)

    @pytest.mark.parametrize("major", [0, -1, "1", 1.5, True, None])
    def test_invalid_major(self, major: object):
        with pytest.raises(DefinitionError, match="definition.yaml: major:"):
            _parse(major=major)

    @pytest.mark.parametrize("key", ["name", "major", "description", "config"])
    def test_missing_required_key(self, key: str):
        data = _definition()
        del data[key]
        with pytest.raises(DefinitionError, match=f"definition.yaml: {key}: missing"):
            parse_definition(data, source="definition.yaml")

    def test_unknown_top_level_key(self):
        with pytest.raises(DefinitionError, match="definition.yaml: extra:"):
            _parse(extra="nope")

    def test_not_a_mapping(self):
        with pytest.raises(DefinitionError, match="definition.yaml: definition:"):
            parse_definition(["nope"], source="definition.yaml")

    def test_description_not_a_string(self):
        with pytest.raises(DefinitionError, match="definition.yaml: description:"):
            _parse(description=7)

    def test_deprecated_not_a_boolean(self):
        with pytest.raises(DefinitionError, match="definition.yaml: deprecated:"):
            _parse(deprecated="yes")

    def test_replaced_by_requires_deprecated(self):
        with pytest.raises(DefinitionError, match="replaced_by: only allowed"):
            _parse(replaced_by="eval/unitxt@2")

    def test_replaced_by_not_a_string(self):
        with pytest.raises(DefinitionError, match="definition.yaml: replaced_by:"):
            _parse(deprecated=True, replaced_by=7)

    @pytest.mark.parametrize(
        "shared_files", ["shared/foo.yaml", [1], [""], 3, False, 0, ""]
    )
    def test_invalid_shared_files(self, shared_files: object):
        with pytest.raises(DefinitionError, match="definition.yaml: shared_files:"):
            _parse(shared_files=shared_files)

    @pytest.mark.parametrize("shared_files", [None, []])
    def test_empty_shared_files(self, shared_files: object):
        assert _parse(shared_files=shared_files).shared_files == ()

    def test_config_not_an_object_schema(self):
        with pytest.raises(DefinitionError, match="definition.yaml: config:"):
            _parse(config={"type": "array", "items": {"type": "string"}})

    def test_config_invalid_json_schema(self):
        with pytest.raises(
            DefinitionError, match="definition.yaml: config: invalid JSON Schema"
        ):
            _parse(
                config={
                    "type": "object",
                    "properties": {},
                    "minProperties": "not-an-integer",
                }
            )

    def test_property_missing_description(self):
        defn = _definition()
        del defn["config"]["properties"]["limit"]["description"]
        with pytest.raises(DefinitionError) as excinfo:
            parse_definition(defn, source="definition.yaml")
        assert str(excinfo.value) == (
            "definition.yaml: config.properties.limit: missing description"
        )

    def test_property_empty_description(self):
        defn = _definition()
        defn["config"]["properties"]["limit"]["description"] = "  "
        with pytest.raises(
            DefinitionError, match="config.properties.limit: missing description"
        ):
            parse_definition(defn, source="definition.yaml")

    def test_nested_property_missing_description(self):
        config = {
            "type": "object",
            "properties": {
                "opts": {
                    "type": "object",
                    "description": "Nested options.",
                    "properties": {"depth": {"type": "integer"}},
                }
            },
        }
        with pytest.raises(DefinitionError) as excinfo:
            _parse(config=config)
        assert str(excinfo.value) == (
            "definition.yaml: config.properties.opts.properties.depth:"
            " missing description"
        )

    def test_inputs_not_a_mapping(self):
        with pytest.raises(DefinitionError, match="definition.yaml: inputs:"):
            _parse(inputs=["model"])

    def test_input_spec_not_a_mapping(self):
        with pytest.raises(DefinitionError, match="definition.yaml: inputs.model:"):
            _parse(inputs={"model": "model"})

    def test_input_missing_type(self):
        with pytest.raises(
            DefinitionError, match="definition.yaml: inputs.model.type: missing"
        ):
            _parse(inputs={"model": {"required": True}})

    @pytest.mark.parametrize(
        "io_type",
        ["Model", "models", "artifact", "file", "directory", "uri", "", None, 1],
    )
    def test_input_bad_type(self, io_type: object):
        with pytest.raises(
            DefinitionError, match="definition.yaml: inputs.model.type: must be one of"
        ):
            _parse(inputs={"model": {"type": io_type}})

    def test_input_unknown_key(self):
        with pytest.raises(
            DefinitionError, match="definition.yaml: inputs.model: unknown key"
        ):
            _parse(inputs={"model": {"type": "model", "accept": ["uri"]}})

    def test_input_required_not_a_boolean(self):
        with pytest.raises(
            DefinitionError, match="definition.yaml: inputs.model.required:"
        ):
            _parse(inputs={"model": {"type": "model", "required": "yes"}})

    def test_input_description_not_a_string(self):
        with pytest.raises(
            DefinitionError, match="definition.yaml: inputs.model.description:"
        ):
            _parse(inputs={"model": {"type": "model", "description": 7}})

    def test_input_defaults(self):
        defn = _parse(inputs={"model": {"type": "fileset"}})
        assert defn.inputs["model"] == IOSpec(
            type="fileset", required=False, description=""
        )

    def test_output_bad_type(self):
        with pytest.raises(
            DefinitionError, match="definition.yaml: outputs.results.type:"
        ):
            _parse(outputs={"results": {"type": "artifact"}})

    def test_output_default_optional(self):
        defn = _parse(outputs={"results": {"type": "bucket"}})
        assert defn.outputs["results"].required is False

    def test_remote_ref_in_property_rejected(self):
        with pytest.raises(DefinitionError) as excinfo:
            _parse(
                config={
                    "type": "object",
                    "properties": {
                        "limit": {
                            "$ref": "https://example.com/schema",
                            "description": "A field.",
                        }
                    },
                }
            )
        assert str(excinfo.value) == (
            "definition.yaml: config.properties.limit.$ref:"
            " only local references (#...) are allowed"
        )

    def test_remote_ref_in_defs_rejected(self):
        with pytest.raises(
            DefinitionError, match=r"config\.\$defs\.foo\.\$ref: only local"
        ):
            _parse(
                config={
                    "type": "object",
                    "properties": {},
                    "$defs": {"foo": {"$ref": "http://example.com/schema"}},
                }
            )

    def test_remote_ref_in_items_rejected(self):
        with pytest.raises(
            DefinitionError, match=r"config\.properties\.tags\.items\.\$ref:"
        ):
            _parse(
                config={
                    "type": "object",
                    "properties": {
                        "tags": {
                            "type": "array",
                            "description": "Tags.",
                            "items": {"$ref": "shared/foo"},
                        }
                    },
                }
            )

    def test_local_ref_allowed(self):
        defn = _parse(
            config={
                "type": "object",
                "properties": {
                    "limit": {"$ref": "#/$defs/limit", "description": "A field."}
                },
                "$defs": {"limit": {"type": "integer"}},
            }
        )
        assert validate_config(defn, {"limit": 3}) == []


class TestLoadDefinition:
    def test_load(self, tmp_path: Path):
        path = tmp_path / "definition.yaml"
        path.write_text(yaml.safe_dump(_definition()), encoding="utf-8")
        defn = load_definition(path)
        assert defn.ref == "eval/unitxt@1"

    def test_load_error_names_the_file(self, tmp_path: Path):
        path = tmp_path / "definition.yaml"
        data = _definition()
        del data["config"]["properties"]["limit"]["description"]
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        with pytest.raises(DefinitionError, match=str(path)) as excinfo:
            load_definition(path)
        assert "missing description" in str(excinfo.value)

    def test_invalid_yaml(self, tmp_path: Path):
        path = tmp_path / "definition.yaml"
        path.write_text("name: [unclosed\n", encoding="utf-8")
        with pytest.raises(DefinitionError, match=f"{path}: invalid YAML"):
            load_definition(path)

    def test_invalid_utf8(self, tmp_path: Path):
        path = tmp_path / "definition.yaml"
        path.write_bytes(b"\xff\xfenot utf-8")
        with pytest.raises(DefinitionError, match=f"{path}: not valid UTF-8"):
            load_definition(path)


class TestValidateConfig:
    def test_valid(self):
        assert validate_config(_parse(), {"limit": 5}) == []

    def test_empty_config_valid(self):
        config = {"type": "object", "properties": {}}
        assert validate_config(_parse(config=config), {}) == []

    def test_unknown_field_message_is_exact(self):
        messages = validate_config(_parse(), {"limit": 0, "batch": 1})
        assert messages == ["unknown field `batch` in `eval/unitxt@1`"]

    def test_unknown_nested_field(self):
        messages = validate_config(
            _nested_definition(), {"opts": {"depth": 1, "extra": 2}}
        )
        assert messages == ["unknown field `opts.extra` in `eval/unitxt@1`"]

    def test_wrong_type(self):
        messages = validate_config(_parse(), {"limit": "many"})
        assert len(messages) == 1
        assert "`config.limit` in `eval/unitxt@1`" in messages[0]
        assert "is not of type 'integer'" in messages[0]
        assert "remove the quotes" not in messages[0]

    def test_quoted_parameter_hint(self):
        messages = validate_config(_parse(), {"limit": "20"})
        assert len(messages) == 1
        assert messages[0].endswith(
            "is not of type 'integer'; the value is the string \"20\"; remove "
            "the quotes around the parameter in build.yaml"
        )

    def test_no_hint_when_the_unquoted_value_still_fails(self):
        messages = validate_config(_parse(), {"limit": "0.5"})
        assert len(messages) == 1
        assert "remove the quotes" not in messages[0]

    def test_required_field_missing(self):
        defn = _parse(
            config={
                "type": "object",
                "required": ["limit"],
                "properties": {"limit": _prop("integer", "Instances per task.")},
            }
        )
        messages = validate_config(defn, {})
        assert messages == ["`config.limit` in `eval/unitxt@1`: required field missing"]

    def test_nested_required_field_missing(self):
        defn = _parse(
            config={
                "type": "object",
                "properties": {
                    "opts": {
                        "type": "object",
                        "description": "Nested options.",
                        "required": ["depth"],
                        "properties": {"depth": _prop("integer", "Search depth.")},
                    }
                },
            }
        )
        messages = validate_config(defn, {"opts": {}})
        assert messages == [
            "`config.opts.depth` in `eval/unitxt@1`: required field missing"
        ]

    def test_bound_violation(self):
        defn = _parse(
            config={
                "type": "object",
                "properties": {
                    "limit": _prop("integer", "Instances per task.", minimum=0)
                },
            }
        )
        messages = validate_config(defn, {"limit": -1})
        assert len(messages) == 1
        assert "`config.limit` in `eval/unitxt@1`" in messages[0]

    def test_config_not_a_mapping(self):
        messages = validate_config(_parse(), "nope")
        assert len(messages) == 1
        assert messages[0].startswith("`config` in `eval/unitxt@1`")

    def test_unresolvable_local_ref_returns_message(self):
        defn = _parse(
            config={
                "type": "object",
                "properties": {
                    "limit": {"$ref": "#/$defs/missing", "description": "A field."}
                },
            }
        )
        messages = validate_config(defn, {"limit": 3})
        assert len(messages) == 1
        assert messages[0].startswith("`config` in `eval/unitxt@1`:")
