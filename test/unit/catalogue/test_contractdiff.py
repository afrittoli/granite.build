#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for gbcommon.catalogue.contractdiff."""

from pathlib import Path

import pytest
import yaml

from gbcommon.catalogue.contractdiff import (
    Change,
    ContractDiff,
    Severity,
    diff_definitions,
    format_diff,
    main,
)
from gbcommon.catalogue.definition import StepDefinition, parse_definition


def _field(
    type_: str = "string", description: str = "A field.", **extra: object
) -> dict:
    """Build a config property schema with a description."""
    prop: dict = {"type": type_, "description": description}
    prop.update(extra)
    return prop


def _config(**fields: dict) -> dict:
    """Build an object config schema with the given properties."""
    return {"type": "object", "properties": dict(fields)}


def _defn(
    config: dict | None = None,
    inputs: dict | None = None,
    outputs: dict | None = None,
    description: str = "Runs a unitxt evaluation of a model.",
    deprecated: bool = False,
    replaced_by: str | None = None,
) -> StepDefinition:
    """Build a parsed step definition with the given parts."""
    data: dict = {
        "name": "eval/unitxt",
        "major": 1,
        "description": description,
        "config": config if config is not None else _config(),
        "deprecated": deprecated,
    }
    if replaced_by is not None:
        data["replaced_by"] = replaced_by
    if inputs is not None:
        data["inputs"] = inputs
    if outputs is not None:
        data["outputs"] = outputs
    return parse_definition(data, source="definition.yaml")


def _diff(
    old_config: dict | None = None,
    new_config: dict | None = None,
    old: StepDefinition | None = None,
    new: StepDefinition | None = None,
    **kwargs: object,
) -> ContractDiff:
    """Diff two definitions built from the given configs (or definitions)."""
    old = old if old is not None else _defn(config=old_config)
    new = new if new is not None else _defn(config=new_config)
    return diff_definitions(old, new, **kwargs)


def _one(diff: ContractDiff) -> Change:
    """Assert the diff has exactly one change and return it."""
    assert len(diff.changes) == 1
    return diff.changes[0]


def _diff_io(
    old_inputs: dict | None = None,
    new_inputs: dict | None = None,
    old_outputs: dict | None = None,
    new_outputs: dict | None = None,
) -> ContractDiff:
    """Diff two definitions that differ only in their inputs or outputs."""
    return diff_definitions(
        _defn(inputs=old_inputs, outputs=old_outputs),
        _defn(inputs=new_inputs, outputs=new_outputs),
    )


class TestSeverity:
    def test_empty_is_none(self):
        assert ContractDiff(()).severity is Severity.NONE

    def test_max_over_changes(self):
        diff = ContractDiff(
            (
                Change(Severity.ADDITIVE, "a", "a"),
                Change(Severity.BEHAVIOUR, "b", "b"),
                Change(Severity.BREAKING, "c", "c"),
            )
        )
        assert diff.severity is Severity.BREAKING

    def test_additive_only(self):
        diff = ContractDiff((Change(Severity.ADDITIVE, "a", "a"),))
        assert diff.severity is Severity.ADDITIVE


class TestNewStep:
    def test_new_step_is_additive(self):
        diff = diff_definitions(None, _defn())
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == "new step `eval/unitxt@1`"

    def test_name_mismatch_raises(self):
        other = parse_definition(
            {
                "name": "eval/bfcl",
                "major": 1,
                "description": "d",
                "config": _config(),
            }
        )
        with pytest.raises(ValueError, match="different names"):
            diff_definitions(_defn(), other)

    def test_major_mismatch_raises(self):
        old = parse_definition(
            {
                "name": "eval/unitxt",
                "major": 1,
                "description": "d",
                "config": _config(),
            }
        )
        new = parse_definition(
            {
                "name": "eval/unitxt",
                "major": 2,
                "description": "d",
                "config": _config(),
            }
        )
        with pytest.raises(ValueError, match="different majors"):
            diff_definitions(old, new)


class TestAdditiveChanges:
    def test_new_optional_config_field_with_default(self):
        diff = _diff(_config(), _config(limit=_field("integer", default=10)))
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.path == "config.limit"
        assert change.message == (
            "adds optional config field `limit` (integer, default 10)"
        )

    def test_new_optional_config_field_without_default(self):
        diff = _diff(_config(), _config(ratio=_field("number")))
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == (
            "adds optional config field `ratio` (number, no default)"
        )

    def test_new_required_config_field_with_default(self):
        diff = _diff(
            _config(),
            {
                "type": "object",
                "required": ["limit"],
                "properties": {"limit": _field(default=10)},
            },
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == (
            "adds required config field `limit` (string, default 10)"
        )

    def test_new_optional_input(self):
        diff = _diff_io(
            new_inputs={"cache": {"type": "dataset", "description": "Cache."}}
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.path == "inputs.cache"
        assert change.message == "adds optional input `cache` (dataset)"

    def test_new_output(self):
        diff = _diff_io(
            new_outputs={"results": {"type": "dataset", "description": "Out."}}
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.path == "outputs.results"
        assert change.message == "adds output `results` (dataset)"

    def test_new_enum_value(self):
        diff = _diff(
            _config(mode=_field(enum=["slow", "fast"])),
            _config(mode=_field(enum=["slow", "fast", "turbo"])),
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == "adds enum value `turbo` to `mode`"

    def test_wider_type_integer_to_number(self):
        diff = _diff(_config(limit=_field("integer")), _config(limit=_field("number")))
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == "widens type of `limit` from integer to number"

    def test_wider_type_added_to_list(self):
        diff = _diff(
            _config(limit=_field(["integer"])),
            _config(limit=_field(["integer", "null"])),
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == (
            "widens type of `limit` from integer to integer or null"
        )

    @pytest.mark.parametrize(
        ("old_extra", "new_extra", "expected"),
        [
            ({"minimum": 5}, {"minimum": 1}, "relaxes minimum of `limit` from 5 to 1"),
            ({"maximum": 1}, {"maximum": 5}, "relaxes maximum of `limit` from 1 to 5"),
            ({"minimum": 5}, {}, "removes minimum of `limit`"),
            ({"maxLength": 3}, {}, "removes maxLength of `limit`"),
        ],
    )
    def test_looser_bound(self, old_extra: dict, new_extra: dict, expected: str):
        old = _config(limit=_field(**old_extra))
        new = _config(limit=_field(**new_extra))
        change = _one(_diff(old, new))
        assert change.severity is Severity.ADDITIVE
        assert change.message == expected

    def test_field_no_longer_required(self):
        diff = _diff(
            {
                "type": "object",
                "required": ["limit"],
                "properties": {"limit": _field()},
            },
            _config(limit=_field()),
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == "field `limit` is no longer required"

    def test_input_required_to_optional(self):
        diff = _diff_io(
            old_inputs={
                "model": {
                    "type": "model",
                    "required": True,
                    "description": "The model.",
                }
            },
            new_inputs={
                "model": {
                    "type": "model",
                    "required": False,
                    "description": "The model.",
                }
            },
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == "input `model` is no longer required"

    def test_changed_description_of_config_field(self):
        diff = _diff(
            _config(limit=_field(description="Old.")),
            _config(limit=_field(description="New.")),
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == "changes description of `limit`"

    def test_changed_description_of_input(self):
        diff = _diff_io(
            old_inputs={"model": {"type": "model", "description": "Old."}},
            new_inputs={"model": {"type": "model", "description": "New."}},
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == "changes description of input `model`"

    def test_additional_properties_false_to_true(self):
        diff = _diff(
            {"type": "object", "additionalProperties": False, "properties": {}},
            {"type": "object", "additionalProperties": True, "properties": {}},
        )
        change = _one(diff)
        assert change.severity is Severity.ADDITIVE
        assert change.message == "allows additional properties in `config`"


class TestBreakingChanges:
    def test_removed_config_field(self):
        diff = _diff(_config(batch=_field(), limit=_field()), _config(limit=_field()))
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.path == "config.batch"
        assert change.message == "removes config field `batch`"

    def test_removed_nested_config_field(self):
        old = _config(unitxt_config=_field("object", properties={"limit": _field()}))
        new = _config(unitxt_config=_field("object", properties={}))
        change = _one(_diff(old, new))
        assert change.severity is Severity.BREAKING
        assert change.path == "config.unitxt_config.limit"
        assert change.message == "removes config field `unitxt_config.limit`"

    def test_removed_input(self):
        diff = _diff_io(
            old_inputs={"model": {"type": "model", "description": "The model."}}
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == "removes input `model`"

    def test_removed_output(self):
        diff = _diff_io(
            old_outputs={"results": {"type": "dataset", "description": "Out."}}
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.path == "outputs.results"
        assert change.message == "removes output `results`"

    def test_optional_made_required(self):
        diff = _diff(
            _config(limit=_field()),
            {
                "type": "object",
                "required": ["limit"],
                "properties": {"limit": _field()},
            },
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == "field `limit` is now required"

    def test_new_required_field_without_default(self):
        diff = _diff(
            _config(),
            {
                "type": "object",
                "required": ["batch"],
                "properties": {"batch": _field("integer")},
            },
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == (
            "adds required config field `batch` (integer, no default)"
        )

    def test_new_required_field_in_nested_object(self):
        diff = _diff(
            _config(opts=_field("object", properties={"a": _field()})),
            _config(
                opts=_field(
                    "object",
                    required=["depth"],
                    properties={"a": _field(), "depth": _field("integer")},
                )
            ),
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.path == "config.opts.depth"
        assert change.message == (
            "adds required config field `opts.depth` (integer, no default)"
        )

    def test_narrower_type_number_to_integer(self):
        diff = _diff(_config(ratio=_field("number")), _config(ratio=_field("integer")))
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == "narrows type of `ratio` from number to integer"

    def test_type_removed_from_list(self):
        diff = _diff(
            _config(limit=_field(["integer", "null"])),
            _config(limit=_field(["integer"])),
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == (
            "narrows type of `limit` from integer or null to integer"
        )

    def test_other_type_change(self):
        diff = _diff(_config(limit=_field("string")), _config(limit=_field("integer")))
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == "changes type of `limit` from string to integer"

    @pytest.mark.parametrize(
        ("old_extra", "new_extra", "expected"),
        [
            ({"minimum": 1}, {"minimum": 5}, "tightens minimum of `limit` from 1 to 5"),
            ({"maximum": 5}, {"maximum": 1}, "tightens maximum of `limit` from 5 to 1"),
            ({}, {"minimum": 0}, "adds minimum of `limit` (0)"),
            ({}, {"minLength": 1}, "adds minLength of `limit` (1)"),
        ],
    )
    def test_tighter_or_new_bound(
        self, old_extra: dict, new_extra: dict, expected: str
    ):
        old = _config(limit=_field(**old_extra))
        new = _config(limit=_field(**new_extra))
        change = _one(_diff(old, new))
        assert change.severity is Severity.BREAKING
        assert change.message == expected

    def test_removed_enum_value(self):
        diff = _diff(
            _config(mode=_field(enum=["slow", "fast"])),
            _config(mode=_field(enum=["fast"])),
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == "removes enum value `slow` from `mode`"

    def test_new_enum_on_unconstrained_field(self):
        diff = _diff(_config(mode=_field()), _config(mode=_field(enum=["fast"])))
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == "adds enum to `mode`"

    def test_input_type_change(self):
        diff = _diff_io(
            old_inputs={"model": {"type": "model", "description": "The model."}},
            new_inputs={"model": {"type": "fileset", "description": "The model."}},
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == ("changes type of input `model` from model to fileset")

    def test_output_type_change(self):
        diff = _diff_io(
            old_outputs={"results": {"type": "dataset", "description": "Out."}},
            new_outputs={"results": {"type": "fileset", "description": "Out."}},
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == (
            "changes type of output `results` from dataset to fileset"
        )

    def test_new_required_input(self):
        diff = _diff_io(new_inputs={"model": {"type": "model", "required": True}})
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == "adds required input `model` (model)"

    def test_input_optional_to_required(self):
        diff = _diff_io(
            old_inputs={"model": {"type": "model", "description": "The model."}},
            new_inputs={
                "model": {
                    "type": "model",
                    "required": True,
                    "description": "The model.",
                }
            },
        )
        change = _one(diff)
        assert change.severity is Severity.BREAKING
        assert change.message == "input `model` is now required"

    @pytest.mark.parametrize("old_additional", [True, None])
    def test_additional_properties_to_false(self, old_additional: object):
        old = {"type": "object", "properties": {}}
        if old_additional is not None:
            old["additionalProperties"] = old_additional
        new = {"type": "object", "additionalProperties": False, "properties": {}}
        change = _one(_diff(old, new))
        assert change.severity is Severity.BREAKING
        assert change.message == "disallows additional properties in `config`"

    def test_additional_properties_as_schema_changed(self):
        old = {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "properties": {},
        }
        new = {
            "type": "object",
            "additionalProperties": {"type": "integer"},
            "properties": {},
        }
        change = _one(_diff(old, new))
        assert change.severity is Severity.BREAKING
        assert change.message == (
            "changes `additionalProperties` of `config`"
            " (not analysed; treated as breaking)"
        )

    def test_additional_properties_false_to_schema_is_breaking(self):
        old = {"type": "object", "additionalProperties": False, "properties": {}}
        new = {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "properties": {},
        }
        diff = _diff(old, new)
        assert diff.severity is Severity.BREAKING
        messages = [change.message for change in diff.changes]
        assert (
            "changes `additionalProperties` of `config`"
            " (not analysed; treated as breaking)" in messages
        )


class TestUnhandledKeywords:
    @pytest.mark.parametrize(
        ("keyword", "old_value", "new_value"),
        [
            ("oneOf", [{"type": "string"}], [{"type": "integer"}]),
            ("anyOf", [{"type": "string"}], [{"type": "integer"}]),
            ("allOf", [{"type": "string"}], [{"type": "integer"}]),
            ("not", {"type": "string"}, {"type": "integer"}),
            ("if", {"type": "string"}, {"type": "integer"}),
            ("then", {"type": "string"}, {"type": "integer"}),
            ("else", {"type": "string"}, {"type": "integer"}),
            ("format", "email", "uri"),
            ("const", "fast", "slow"),
            ("pattern", "^a", "^b"),
            ("$ref", "#/$defs/a", "#/$defs/b"),
            ("prefixItems", [{"type": "string"}], [{"type": "integer"}]),
            ("dependentRequired", {"a": ["b"]}, {"a": ["c"]}),
        ],
    )
    def test_changed_keyword_is_breaking(
        self, keyword: str, old_value: object, new_value: object
    ):
        old = _config(mode=_field(**{keyword: old_value}))
        new = _config(mode=_field(**{keyword: new_value}))
        change = _one(_diff(old, new))
        assert change.severity is Severity.BREAKING
        assert change.path == "config.mode"
        assert change.message == (
            f"changes `{keyword}` of `mode` (not analysed; treated as breaking)"
        )

    def test_added_keyword_is_breaking(self):
        change = _one(
            _diff(_config(mode=_field()), _config(mode=_field(format="email")))
        )
        assert change.severity is Severity.BREAKING
        assert change.message == (
            "changes `format` of `mode` (not analysed; treated as breaking)"
        )

    def test_removed_keyword_is_breaking(self):
        change = _one(
            _diff(_config(mode=_field(format="email")), _config(mode=_field()))
        )
        assert change.severity is Severity.BREAKING
        assert change.message == (
            "changes `format` of `mode` (not analysed; treated as breaking)"
        )

    def test_root_keyword_changed(self):
        old = dict(
            _config(limit=_field()), patternProperties={"^x_": {"type": "string"}}
        )
        new = dict(
            _config(limit=_field()), patternProperties={"^y_": {"type": "string"}}
        )
        change = _one(_diff(old, new))
        assert change.severity is Severity.BREAKING
        assert change.path == "config"
        assert change.message == (
            "changes `patternProperties` of `config`"
            " (not analysed; treated as breaking)"
        )

    def test_defs_changed_at_root(self):
        old = dict(_config(), **{"$defs": {"foo": {"type": "string"}}})
        new = dict(_config(), **{"$defs": {"foo": {"type": "integer"}}})
        change = _one(_diff(old, new))
        assert change.severity is Severity.BREAKING
        assert change.path == "config"
        assert change.message == (
            "changes `$defs` of `config` (not analysed; treated as breaking)"
        )

    def test_keyword_in_nested_object(self):
        old = _config(opts=_field("object", properties={"a": _field()}))
        new = _config(opts=_field("object", properties={"a": _field(pattern="^a")}))
        change = _one(_diff(old, new))
        assert change.path == "config.opts.a"
        assert change.message == (
            "changes `pattern` of `opts.a` (not analysed; treated as breaking)"
        )

    @pytest.mark.parametrize(
        ("keyword", "old_value", "new_value"),
        [("title", "Old", "New"), ("examples", ["old"], ["new"])],
    )
    def test_handled_ignored_keywords(
        self, keyword: str, old_value: object, new_value: object
    ):
        old = _config(mode=_field(**{keyword: old_value}))
        new = _config(mode=_field(**{keyword: new_value}))
        assert _diff(old, new).changes == ()


class TestBehaviourChanges:
    def test_changed_default_value(self):
        diff = _diff(
            _config(limit=_field("integer", default=0)),
            _config(limit=_field("integer", default=10)),
        )
        change = _one(diff)
        assert change.severity is Severity.BEHAVIOUR
        assert change.message == "changes default of `limit` from 0 to 10"

    def test_changed_default_of_string_field(self):
        diff = _diff(
            _config(output=_field(default="output")),
            _config(output=_field(default="out")),
        )
        change = _one(diff)
        assert change.message == ('changes default of `output` from "output" to "out"')

    def test_default_integer_to_boolean(self):
        diff = _diff(
            _config(limit=_field(["integer", "boolean"], default=1)),
            _config(limit=_field(["integer", "boolean"], default=True)),
        )
        change = _one(diff)
        assert change.severity is Severity.BEHAVIOUR
        assert change.message == "changes default of `limit` from 1 to true"

    def test_default_integer_to_float(self):
        diff = _diff(
            _config(limit=_field("number", default=1)),
            _config(limit=_field("number", default=1.0)),
        )
        change = _one(diff)
        assert change.severity is Severity.BEHAVIOUR
        assert change.message == "changes default of `limit` from 1 to 1.0"

    def test_deprecated(self):
        diff = _diff(
            old=_defn(),
            new=_defn(deprecated=True, replaced_by="eval/unitxt@2"),
        )
        change = _one(diff)
        assert change.severity is Severity.BEHAVIOUR
        assert change.message == (
            "marks the step deprecated (replaced by `eval/unitxt@2`)"
        )

    def test_content_hash_change(self):
        diff = diff_definitions(
            _defn(), _defn(), old_content_hash="aaa", new_content_hash="bbb"
        )
        change = _one(diff)
        assert change.severity is Severity.BEHAVIOUR
        assert change.message == "implementation changed; contract unchanged"

    def test_content_hash_same(self):
        diff = diff_definitions(
            _defn(), _defn(), old_content_hash="aaa", new_content_hash="aaa"
        )
        assert diff.changes == ()

    def test_content_hash_ignored_when_contract_changed(self):
        diff = diff_definitions(
            _defn(config=_config()),
            _defn(config=_config(limit=_field(default=10))),
            old_content_hash="aaa",
            new_content_hash="bbb",
        )
        _one(diff)


class TestUnchanged:
    def test_no_changes(self):
        config = _config(limit=_field("integer", default=0, minimum=0))
        assert _diff(config, config).changes == ()

    def test_same_unhandled_keyword_no_change(self):
        config = _config(mode=_field(pattern="^a"))
        assert _diff(config, config).changes == ()

    def test_nested_field_paths(self):
        old = _config(
            unitxt_config=_field("object", properties={"limit": _field(default=0)})
        )
        new = _config(
            unitxt_config=_field("object", properties={"limit": _field(default=10)})
        )
        change = _one(_diff(old, new))
        assert change.path == "config.unitxt_config.limit"
        assert change.message == (
            "changes default of `unitxt_config.limit` from 0 to 10"
        )


class TestFormatDiff:
    def test_no_changes(self):
        diff = ContractDiff(())
        assert format_diff(diff, "eval/unitxt@1") == (
            "**eval/unitxt@1: none**\n\nNo contract change."
        )

    def test_heading_and_bullets(self):
        diff = ContractDiff(
            (
                Change(
                    Severity.ADDITIVE,
                    "config.limit",
                    "adds optional config field `limit`",
                ),
                Change(
                    Severity.BREAKING, "config.batch", "removes config field `batch`"
                ),
                Change(
                    Severity.BEHAVIOUR, "config.ratio", "changes default of `ratio`"
                ),
            )
        )
        assert format_diff(diff, "eval/unitxt@1") == (
            "**eval/unitxt@1: breaking**\n"
            "\n"
            "- removes config field `batch`\n"
            "- changes default of `ratio`\n"
            "- adds optional config field `limit`"
        )

    def test_sorted_by_path_within_severity(self):
        diff = ContractDiff(
            (
                Change(Severity.ADDITIVE, "config.zeta", "adds `zeta`"),
                Change(Severity.ADDITIVE, "config.alpha", "adds `alpha`"),
            )
        )
        rendered = format_diff(diff, "eval/unitxt@1")
        assert rendered.index("`alpha`") < rendered.index("`zeta`")


class TestMain:
    def _write(self, tmp_path: Path, name: str, config: dict) -> Path:
        path = tmp_path / name
        path.write_text(
            yaml.safe_dump(
                {
                    "name": "eval/unitxt",
                    "major": 1,
                    "description": "Runs a unitxt evaluation of a model.",
                    "config": config,
                }
            ),
            encoding="utf-8",
        )
        return path

    def test_additive_returns_zero(self, tmp_path: Path, capsys):
        old = self._write(tmp_path, "old.yaml", _config())
        new = self._write(
            tmp_path, "new.yaml", _config(limit=_field("integer", default=10))
        )
        assert main([str(old), str(new)]) == 0
        out = capsys.readouterr().out
        assert "**eval/unitxt@1: additive**" in out
        assert "adds optional config field `limit` (integer, default 10)" in out

    def test_breaking_returns_one(self, tmp_path: Path, capsys):
        old = self._write(tmp_path, "old.yaml", _config(batch=_field()))
        new = self._write(tmp_path, "new.yaml", _config())
        assert main([str(old), str(new)]) == 1
        out = capsys.readouterr().out
        assert "**eval/unitxt@1: breaking**" in out

    def test_usage_error_returns_two(self, tmp_path: Path, capsys):
        assert main([str(tmp_path / "only.yaml")]) == 2
        assert "usage:" in capsys.readouterr().err

    def test_load_error_returns_two(self, tmp_path: Path, capsys):
        missing = tmp_path / "missing.yaml"
        assert main([str(missing), str(missing)]) == 2
        assert "error:" in capsys.readouterr().err

    def test_invalid_yaml_returns_two(self, tmp_path: Path, capsys):
        old = self._write(tmp_path, "old.yaml", _config())
        broken = tmp_path / "broken.yaml"
        broken.write_text("name: [unclosed\n", encoding="utf-8")
        assert main([str(old), str(broken)]) == 2
        assert "invalid YAML" in capsys.readouterr().err

    def test_major_mismatch_returns_two(self, tmp_path: Path, capsys):
        path = self._write(tmp_path, "old.yaml", _config())
        other = tmp_path / "new.yaml"
        other.write_text(
            yaml.safe_dump(
                {
                    "name": "eval/unitxt",
                    "major": 2,
                    "description": "Runs a unitxt evaluation of a model.",
                    "config": _config(),
                }
            ),
            encoding="utf-8",
        )
        assert main([str(path), str(other)]) == 2
        assert "different majors" in capsys.readouterr().err
