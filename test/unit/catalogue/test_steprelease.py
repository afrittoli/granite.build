#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for :mod:`gbcommon.catalogue.steprelease`."""

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from gbcommon.catalogue.contenthash import step_content_hash
from gbcommon.catalogue.contractdiff import Change, ContractDiff, Severity
from gbcommon.catalogue.definition import IOSpec, StepDefinition, parse_definition
from gbcommon.catalogue.implementations import find_implementations
from gbcommon.catalogue.release import ReleaseError
from gbcommon.catalogue.signing import (
    SignatureError,
    generate_keypair,
    sign_blob,
)
from gbcommon.catalogue.steprelease import (
    STEP_RELEASE_SCHEMA,
    ContractDescription,
    ImplementationDescription,
    StepDescription,
    StepReleaseRecord,
    _description_mismatch,
    build_step_release_record,
    bump_of,
    check_bump,
    definition_from_yaml,
    find_definition_file,
    parse_tag,
    parse_version,
    required_bump,
    sign_step_release,
    tag_for,
    verify_step_release,
    verify_step_tree,
)

_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_SOURCE = "https://git.example.com/acme/eval-steps"
_IMAGE = "localhost:5001/acme/toy@sha256:" + "cd" * 32


def _definition(
    name: str = "eval/unitxt",
    major: int = 1,
    version: str | None = "1.0.0",
    limit_default: int = 0,
    extra_field: bool = False,
) -> str:
    """Render a minimal valid definition.yaml."""
    properties: dict = {
        "limit": {
            "type": "integer",
            "description": "Instances per task.",
            "default": limit_default,
        }
    }
    if extra_field:
        properties["batch"] = {"type": "integer", "description": "Batch size."}
    data: dict = {
        "name": name,
        "major": major,
        "description": "A test step.",
        "config": {"type": "object", "properties": properties},
    }
    if version is not None:
        data["version"] = version
    return yaml.safe_dump(data, sort_keys=False)


def _defn(text: str) -> StepDefinition:
    """Parse a definition from YAML text."""
    return parse_definition(yaml.safe_load(text), source="definition.yaml")


def _step(
    root: Path,
    directory: str = "eval/unitxt",
    definition: str | None = None,
    implementation: str = "print('hello')\n",
) -> None:
    """Add a step definition and an implementation file to ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    (root / directory).mkdir(parents=True, exist_ok=True)
    (root / directory / "definition.yaml").write_text(
        definition or _definition(), encoding="utf-8"
    )
    (root / directory / "main.py").write_text(implementation, encoding="utf-8")


def _implementation(
    root: Path,
    directory: str,
    implements: str = "eval/unitxt@1",
    environments: dict | None = None,
    requires: list | None = None,
    template: bool = False,
) -> None:
    """Add an implementation directory to the step at ``root``.

    The implementation carries the fields the description reads
    (``implements``, ``environment_configs``,
    ``requires_environment_variables``); a template one is written as a
    ``step-template.yaml`` the record build renders.
    """
    impl = root / "eval/unitxt" / directory
    impl.mkdir(parents=True, exist_ok=True)
    data: dict = {"name": "unitxt", "implements": implements}
    if environments is not None:
        data["environment_configs"] = environments
    if requires is not None:
        data["requires_environment_variables"] = requires
    name = "step-template.yaml" if template else "step.yaml"
    (impl / name).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _raw_implementation(root: Path, directory: str, text: str) -> Path:
    """Write a ``step.yaml`` in ``directory`` verbatim; return its path."""
    impl = root / "eval/unitxt" / directory
    impl.mkdir(parents=True, exist_ok=True)
    path = impl / "step.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _definition_with_shared(shared_files: list[str]) -> str:
    """Render a valid definition.yaml that declares ``shared_files``."""
    data = yaml.safe_load(_definition())
    data["shared_files"] = shared_files
    return yaml.safe_dump(data, sort_keys=False)


def _impl(
    directory: str,
    environments: dict[str, tuple[str, ...]] | None = None,
    requires: tuple[str, ...] = (),
) -> ImplementationDescription:
    """A minimal implementation description with a fixed ``dir``."""
    return ImplementationDescription(
        dir=directory,
        environments=environments or {},
        requires_environment_variables=requires,
    )


def _description(
    implementations: tuple[ImplementationDescription, ...] = (),
    config: dict | None = None,
    inputs: dict[str, IOSpec] | None = None,
    outputs: dict[str, IOSpec] | None = None,
) -> StepDescription:
    """The description of the step ``_definition`` and ``_implementation`` build.

    The contract defaults to ``_definition``'s config schema and no inputs
    or outputs; the parts can be overridden.
    """
    return StepDescription(
        contract=ContractDescription(
            config=config if config is not None else _definition_config(),
            inputs=inputs or {},
            outputs=outputs or {},
        ),
        implementations=implementations,
    )


def _definition_config() -> dict:
    """The config schema ``_definition`` writes, as a parsed mapping."""
    return {
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "description": "Instances per task.",
                "default": 0,
            }
        },
    }


def _record(**overrides: object) -> StepReleaseRecord:
    """Build a valid step release record, with optional overrides."""
    data: dict = {
        "step": "eval/unitxt",
        "version": "1.2.0",
        "source": _SOURCE,
        "commit": _COMMIT,
        "dir": "eval/unitxt",
        "content_hash": "sha256:" + "ab" * 32,
        "images": (),
        "description": _description(),
    }
    data.update(overrides)
    return StepReleaseRecord(**data)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# versions and bumps
# ---------------------------------------------------------------------------


def test_parse_version() -> None:
    assert parse_version("2.3.0") == (2, 3, 0)
    assert parse_version("0.0.1") == (0, 0, 1)


@pytest.mark.parametrize("version", ["1.2", "v1.2.3", "1.2.3.4", "1.2.x", "", None, 1])
def test_parse_version_rejects_bad(version: object) -> None:
    with pytest.raises(ReleaseError, match="MAJOR.MINOR.PATCH"):
        parse_version(version)


@pytest.mark.parametrize("version", ["01.2.3", "1.02.3", "1.2.03", "00.0.1", "1.2.030"])
def test_parse_version_rejects_leading_zeros(version: str) -> None:
    # A version has exactly one spelling: "01.2.3" must not parse as an
    # alias of "1.2.3" that a string comparison or tag lookup could miss.
    with pytest.raises(ReleaseError, match="MAJOR.MINOR.PATCH"):
        parse_version(version)


def test_record_from_json_rejects_leading_zero_version() -> None:
    record = _record(version="01.2.3")
    with pytest.raises(ReleaseError, match="version:"):
        StepReleaseRecord.from_json(record.to_canonical_json())


def test_parse_tag_rejects_leading_zero_version() -> None:
    assert parse_tag("eval/unitxt/v01.2.3") is None


def test_bump_of() -> None:
    assert bump_of("1.2.3", "1.2.4") == "patch"
    assert bump_of("1.2.3", "1.3.0") == "minor"
    assert bump_of("1.2.3", "2.0.0") == "major"
    assert bump_of("1.2.3", "2.1.0") == "major"


@pytest.mark.parametrize(
    "old,new", [("1.2.3", "1.2.3"), ("1.2.3", "1.2.2"), ("2.0.0", "1.9.9")]
)
def test_bump_of_rejects_non_increase(old: str, new: str) -> None:
    with pytest.raises(ReleaseError, match="not higher than the previous release"):
        bump_of(old, new)


# ---------------------------------------------------------------------------
# tags
# ---------------------------------------------------------------------------


def test_tag_for() -> None:
    assert tag_for("eval/unitxt", "2.3.0") == "eval/unitxt/v2.3.0"
    assert tag_for("train", "0.1.0") == "train/v0.1.0"


def test_tag_for_rejects_bad_step() -> None:
    with pytest.raises(ReleaseError, match="step name"):
        tag_for("Eval/unitxt", "2.3.0")


def test_tag_for_rejects_bad_version() -> None:
    with pytest.raises(ReleaseError, match="MAJOR.MINOR.PATCH"):
        tag_for("eval/unitxt", "2.3")


def test_parse_tag() -> None:
    assert parse_tag("eval/unitxt/v2.3.0") == ("eval/unitxt", "2.3.0")
    assert parse_tag("train/v0.1.0") == ("train", "0.1.0")


@pytest.mark.parametrize(
    "tag",
    [
        "eval/unitxt/2.3.0",  # no v prefix
        "eval/unitxt/v2.3",  # not semver
        "v1.2.3",  # no step part
        "eval/unitxt/latest",  # not a version
        "Eval/unitxt/v1.2.3",  # invalid step name
        "eval/unitxt",  # no version part
        "",
    ],
)
def test_parse_tag_rejects(tag: str) -> None:
    assert parse_tag(tag) is None


def test_tag_round_trip() -> None:
    step, version = "eval/unitxt", "2.3.0"
    assert parse_tag(tag_for(step, version)) == (step, version)


# ---------------------------------------------------------------------------
# required_bump and check_bump
# ---------------------------------------------------------------------------


def test_required_bump_breaking_is_major() -> None:
    old = _defn(_definition())
    # Narrows the type of `limit`: a breaking change.
    breaking = yaml.safe_dump(
        {
            "name": "eval/unitxt",
            "major": 1,
            "version": "1.1.0",
            "description": "A test step.",
            "config": {
                "type": "object",
                "properties": {
                    "limit": {"type": "string", "description": "Instances per task."}
                },
            },
        },
        sort_keys=False,
    )
    new = _defn(breaking)
    assert required_bump(old, new) == "major"


def test_required_bump_additive_is_minor() -> None:
    old = _defn(_definition())
    additive = yaml.safe_dump(
        {
            "name": "eval/unitxt",
            "major": 1,
            "version": "1.1.0",
            "description": "A test step.",
            "config": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Instances per task.",
                        "default": 0,
                    },
                    "batch": {
                        "type": "integer",
                        "description": "Batch size.",
                    },
                },
            },
        },
        sort_keys=False,
    )
    assert required_bump(old, _defn(additive)) == "minor"


def test_required_bump_unchanged_contract_is_patch() -> None:
    old = _defn(_definition())
    # contractdiff classifies a changed default as BEHAVIOUR, not ADDITIVE;
    # only a compatible addition is a minor bump, so this is a patch.
    new = _defn(_definition(limit_default=1))
    assert required_bump(old, new) == "patch"


def test_required_bump_major_change_is_major() -> None:
    old = _defn(_definition())
    new = _defn(_definition(major=2, version="2.0.0"))
    assert required_bump(old, new) == "major"


def test_required_bump_rejects_different_steps() -> None:
    with pytest.raises(ValueError, match="different names"):
        required_bump(_defn(_definition()), _defn(_definition(name="eval/other")))


def test_check_bump_allows_equal_and_higher() -> None:
    check_bump("1.0.0", "1.0.1", "patch")
    check_bump("1.0.0", "1.1.0", "patch")
    check_bump("1.0.0", "2.0.0", "patch")
    check_bump("1.0.0", "1.1.0", "minor")
    check_bump("1.0.0", "2.0.0", "minor")
    check_bump("1.0.0", "2.0.0", "major")


def test_check_bump_refuses_lower_bump() -> None:
    changes = ContractDiff(
        (Change(Severity.BREAKING, "config.limit", "narrows type of `limit`"),)
    )
    with pytest.raises(ReleaseError) as excinfo:
        check_bump("1.2.0", "1.2.1", "major", changes)
    message = str(excinfo.value)
    assert "requires a major bump" in message
    assert "1.2.0 -> 1.2.1" in message
    assert "narrows type of `limit`" in message


def test_check_bump_refuses_minor_when_major_required() -> None:
    with pytest.raises(ReleaseError, match="requires a major bump"):
        check_bump("1.2.0", "1.3.0", "major")


def test_check_bump_refuses_patch_when_minor_required() -> None:
    with pytest.raises(ReleaseError, match="requires a minor bump"):
        check_bump("1.2.0", "1.2.1", "minor")


def test_check_bump_refuses_downgrade() -> None:
    with pytest.raises(ReleaseError, match="not higher than the previous release"):
        check_bump("1.3.0", "1.2.9", "patch")


def test_check_bump_rejects_bad_required() -> None:
    with pytest.raises(ReleaseError, match="must be one of"):
        check_bump("1.0.0", "1.0.1", "huge")


# ---------------------------------------------------------------------------
# record serialisation
# ---------------------------------------------------------------------------


def test_record_round_trip() -> None:
    record = _record(images=("localhost:5001/acme/toy@sha256:" + "cd" * 32,))
    parsed = StepReleaseRecord.from_json(record.to_canonical_json())
    assert parsed == record


def test_record_canonical_json_is_deterministic() -> None:
    record = _record()
    obj = json.loads(record.to_canonical_json())
    assert obj["schema"] == STEP_RELEASE_SCHEMA
    # Keys sorted, separators compact.
    assert record.to_canonical_json() == json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"step": "Eval/unitxt"}, "step:"),
        ({"version": "1.2"}, "version:"),
        ({"source": ""}, "source:"),
        ({"source": "https://git.example.com/acme/eval-steps.git"}, "canonical"),
        ({"commit": "abc"}, "commit:"),
        ({"dir": "../escape"}, "dir:"),
        ({"content_hash": "deadbeef"}, "content_hash:"),
        ({"images": ("ubuntu:latest",)}, "images:"),
    ],
)
def test_record_from_json_rejects_bad_fields(overrides: dict, match: str) -> None:
    record = _record(**overrides)
    with pytest.raises(ReleaseError, match=match):
        StepReleaseRecord.from_json(record.to_canonical_json())


def test_record_from_json_rejects_bad_schema() -> None:
    data = json.loads(_record().to_canonical_json())
    data["schema"] = "gb-step-release/v0"
    with pytest.raises(ReleaseError, match="schema must be"):
        StepReleaseRecord.from_json(json.dumps(data).encode("utf-8"))


def test_record_from_json_rejects_unknown_key() -> None:
    data = json.loads(_record().to_canonical_json())
    data["extra"] = "nope"
    with pytest.raises(ReleaseError, match="unknown key 'extra'"):
        StepReleaseRecord.from_json(json.dumps(data).encode("utf-8"))


def test_record_from_json_rejects_missing_key() -> None:
    data = json.loads(_record().to_canonical_json())
    del data["commit"]
    with pytest.raises(ReleaseError, match="missing key 'commit'"):
        StepReleaseRecord.from_json(json.dumps(data).encode("utf-8"))


def test_record_from_json_rejects_bad_json() -> None:
    with pytest.raises(ReleaseError, match="not valid JSON"):
        StepReleaseRecord.from_json(b"{nope")
    with pytest.raises(ReleaseError, match="not valid UTF-8"):
        StepReleaseRecord.from_json(b"\xff\xfe")


def test_record_round_trips_the_description() -> None:
    record = _record(
        description=_description(
            implementations=(
                ImplementationDescription(
                    dir="skypilot",
                    environments={"Skypilot": ("slurm", "kubernetes")},
                    requires_environment_variables=("CPU_PARTITION", "GPU_TYPE"),
                ),
            ),
            inputs={"model": IOSpec(type="model", required=False, description="")},
            outputs={
                "results": IOSpec(
                    type="dataset", required=True, description="The scores."
                )
            },
        )
    )
    parsed = StepReleaseRecord.from_json(record.to_canonical_json())
    assert parsed == record


def test_record_from_json_rejects_missing_description() -> None:
    data = json.loads(_record().to_canonical_json())
    del data["description"]
    with pytest.raises(ReleaseError, match="missing key 'description'"):
        StepReleaseRecord.from_json(json.dumps(data).encode("utf-8"))


def _full_description_json() -> dict:
    """The JSON object form of a description with one implementation."""
    return json.loads(
        _record(
            description=_description(
                implementations=(
                    ImplementationDescription(
                        dir="skypilot",
                        environments={"Skypilot": ("slurm",)},
                        requires_environment_variables=("GPU_TYPE",),
                    ),
                ),
                inputs={"model": IOSpec(type="model")},
            )
        ).to_canonical_json()
    )["description"]


@pytest.mark.parametrize(
    "mutate,match",
    [
        (lambda d: d.__setitem__("contract", "x"), "description.contract:"),
        (lambda d: d.__setitem__("extra", 1), "unknown key 'extra'"),
        (lambda d: d.pop("implementations"), "missing key 'implementations'"),
        (lambda d: d["contract"].__setitem__("config", "x"), "contract.config:"),
        (lambda d: d["contract"].pop("inputs"), "missing key 'inputs'"),
        (lambda d: d["contract"]["inputs"].__setitem__("model", "x"), "inputs.model:"),
        (
            lambda d: d["contract"]["inputs"]["model"].__setitem__("type", "wand"),
            "inputs.model.type:",
        ),
        (
            lambda d: d["contract"]["inputs"]["model"].__setitem__("required", "yes"),
            "inputs.model.required:",
        ),
        (
            lambda d: d["contract"]["inputs"]["model"].__setitem__("extra", 1),
            "unknown key 'extra'",
        ),
        (lambda d: d.__setitem__("implementations", "x"), "implementations:"),
        # The list holds one implementation, so the appended entry is the
        # second: the parser names its index, 1.
        (lambda d: d["implementations"].append("x"), "implementations\\[1\\]:"),
        (
            lambda d: d["implementations"][0].pop("dir"),
            "missing key 'dir'",
        ),
        (
            lambda d: d["implementations"][0].__setitem__("dir", "a/b"),
            "implementations\\[0\\].dir:",
        ),
        (
            lambda d: d["implementations"][0].__setitem__("environments", "x"),
            "must map class names to lists of strings",
        ),
        (
            lambda d: d["implementations"][0]["environments"].__setitem__(
                "Skypilot", "slurm"
            ),
            "must map class names to lists of strings",
        ),
        (
            lambda d: d["implementations"][0]["environments"].__setitem__(
                "Skypilot", ["slurm", 1]
            ),
            "must map class names to lists of strings",
        ),
        (
            lambda d: d["implementations"][0].__setitem__(
                "requires_environment_variables", "GPU_TYPE"
            ),
            "requires_environment_variables:",
        ),
        (
            lambda d: d["implementations"][0].__setitem__(
                "requires_environment_variables", ["GPU_TYPE", 1]
            ),
            "requires_environment_variables:",
        ),
    ],
)
def test_record_from_json_rejects_malformed_descriptions(mutate, match: str) -> None:
    description = _full_description_json()
    mutate(description)
    data = json.loads(_record().to_canonical_json())
    data["description"] = description
    with pytest.raises(ReleaseError, match=match):
        StepReleaseRecord.from_json(json.dumps(data).encode("utf-8"))


# ---------------------------------------------------------------------------
# building and verifying
# ---------------------------------------------------------------------------


def test_find_definition_file_prefers_definition_yaml(tmp_path: Path) -> None:
    _step(tmp_path)
    assert find_definition_file(tmp_path, "eval/unitxt") == (
        tmp_path / "eval/unitxt" / "definition.yaml"
    )


def test_find_definition_file_in_definitions_dir(tmp_path: Path) -> None:
    _step(tmp_path)
    (tmp_path / "eval/unitxt" / "definition.yaml").unlink()
    definitions = tmp_path / "eval/unitxt" / "definitions"
    definitions.mkdir()
    (definitions / "unitxt.yaml").write_text(_definition(), encoding="utf-8")
    assert find_definition_file(tmp_path, "eval/unitxt") == definitions / "unitxt.yaml"


def test_find_definition_file_rejects_missing(tmp_path: Path) -> None:
    _step(tmp_path)
    (tmp_path / "eval/unitxt" / "definition.yaml").unlink()
    with pytest.raises(ReleaseError, match="no definition.yaml found"):
        find_definition_file(tmp_path, "eval/unitxt")


def test_find_definition_file_rejects_several(tmp_path: Path) -> None:
    _step(tmp_path)
    definitions = tmp_path / "eval/unitxt" / "definitions"
    definitions.mkdir()
    (definitions / "a.yaml").write_text(_definition(), encoding="utf-8")
    (definitions / "b.yaml").write_text(_definition(), encoding="utf-8")
    with pytest.raises(ReleaseError, match="more than one definition"):
        find_definition_file(tmp_path, "eval/unitxt")


@pytest.mark.parametrize(
    "step_dir",
    [
        "a\\..\\b",  # backslash: a separator on Windows, so this escapes
        "a\\b",
        ":(glob)eval",  # leading ':': git pathspec magic
        ":foo",
    ],
)
def test_find_definition_file_rejects_backslash_and_colon(step_dir: str) -> None:
    with pytest.raises(ReleaseError, match="step dir must be"):
        find_definition_file(Path("/repo"), step_dir)


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"dir": "a\\..\\b"}, "dir:"),
        ({"dir": ":(glob)eval"}, "dir:"),
    ],
)
def test_record_from_json_rejects_bad_step_dirs(overrides: dict, match: str) -> None:
    record = _record(**overrides)
    with pytest.raises(ReleaseError, match=match):
        StepReleaseRecord.from_json(record.to_canonical_json())


def test_build_step_release_record(tmp_path: Path) -> None:
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    expected = step_content_hash(tmp_path, "eval/unitxt", (), ())
    assert record == _record(
        version="1.0.0",
        content_hash=expected,
        images=(),
        description=_description(),
    )


def test_build_step_release_record_requires_version(tmp_path: Path) -> None:
    _step(tmp_path, definition=_definition(version=None))
    with pytest.raises(ReleaseError, match="carries no version"):
        build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)


def test_build_step_release_record_rejects_bad_commit(tmp_path: Path) -> None:
    _step(tmp_path)
    with pytest.raises(ReleaseError, match="commit must be"):
        build_step_release_record(tmp_path, "eval/unitxt", "abc", source=_SOURCE)


def test_build_step_release_record_canonicalises_source(tmp_path: Path) -> None:
    _step(tmp_path)
    record = build_step_release_record(
        tmp_path,
        "eval/unitxt",
        _COMMIT,
        source=f"{_SOURCE}.git",
    )
    assert record.source == _SOURCE


# ---------------------------------------------------------------------------
# the description
# ---------------------------------------------------------------------------


def test_build_describes_the_implementations_sorted(tmp_path: Path) -> None:
    _step(tmp_path)
    _implementation(
        tmp_path,
        "skypilot",
        environments={"Skypilot": {"subtypes": ["slurm", "kubernetes"]}},
        requires=["GPU_TYPE", "CPU_PARTITION"],
    )
    _implementation(tmp_path, "bash", environments={"Bash": None})
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert record.description == _description(
        implementations=(
            ImplementationDescription(
                dir="bash",
                environments={"Bash": ()},
                requires_environment_variables=(),
            ),
            ImplementationDescription(
                dir="skypilot",
                environments={"Skypilot": ("slurm", "kubernetes")},
                requires_environment_variables=("CPU_PARTITION", "GPU_TYPE"),
            ),
        )
    )


@pytest.mark.parametrize(
    "entry,expected",
    [
        (None, ()),  # a null class entry
        ({}, ()),  # an entry with no subtypes
        ({"subtypes": []}, ()),  # an empty subtypes list
        ({"subtypes": "kubernetes"}, ("kubernetes",)),  # a scalar
        ({"subtypes": ["aws", "kubernetes"]}, ("aws", "kubernetes")),
    ],
)
def test_build_reads_subtypes_as_declared(
    tmp_path: Path, entry: object, expected: tuple
) -> None:
    _step(tmp_path)
    _implementation(tmp_path, "impl", environments={"Skypilot": entry})
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    (implementation,) = record.description.implementations
    assert implementation.environments == {"Skypilot": expected}


def test_build_reads_requires_environment_variables_sorted(tmp_path: Path) -> None:
    _step(tmp_path)
    _implementation(tmp_path, "a", requires=["B", "A"])
    _implementation(tmp_path, "b")
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert [
        (impl.dir, impl.requires_environment_variables)
        for impl in record.description.implementations
    ] == [("a", ("A", "B")), ("b", ())]


def test_build_describes_a_template_only_implementation(tmp_path: Path) -> None:
    _step(tmp_path)
    _implementation(
        tmp_path,
        "tpl",
        environments={"Skypilot": {"subtypes": ["slurm"]}},
        requires=["GPU_TYPE"],
        template=True,
    )
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert record.description.implementations == (
        ImplementationDescription(
            dir="tpl",
            environments={"Skypilot": ("slurm",)},
            requires_environment_variables=("GPU_TYPE",),
        ),
    )


def test_build_renders_a_template_with_the_declared_image(tmp_path: Path) -> None:
    _step(tmp_path)
    template = tmp_path / "eval/unitxt/tpl/step-template.yaml"
    template.parent.mkdir(parents=True)
    template.write_text(
        "name: unitxt\n"
        "implements: eval/unitxt@1\n"
        "environment_configs:\n"
        "  Skypilot:\n"
        "    subtypes:\n"
        "      - slurm\n"
        f"docker:\n  image: ${{IMAGE_REF}}\n",
        encoding="utf-8",
    )
    record = build_step_release_record(
        tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE, images=(_IMAGE,)
    )
    assert record.description.implementations == (
        ImplementationDescription(
            dir="tpl",
            environments={"Skypilot": ("slurm",)},
            requires_environment_variables=(),
        ),
    )


def test_build_refuses_a_template_that_cannot_be_rendered(
    tmp_path: Path,
) -> None:
    _step(tmp_path)
    template = tmp_path / "eval/unitxt/tpl/step-template.yaml"
    template.parent.mkdir(parents=True)
    # The template needs an image reference, but the step declares none.
    template.write_text(
        "name: unitxt\n"
        "implements: eval/unitxt@1\n"
        f"docker:\n  image: ${{IMAGE_REF}}\n",
        encoding="utf-8",
    )
    with pytest.raises(ReleaseError, match="step-template.yaml"):
        build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)


@pytest.mark.parametrize(
    "directory,implements",
    [
        ("other-step", "eval/other@1"),
        ("other-major", "eval/unitxt@2"),
    ],
)
def test_build_lists_no_implementation_of_another_step(
    tmp_path: Path, directory: str, implements: str
) -> None:
    _step(tmp_path)
    _implementation(tmp_path, directory, implements=implements)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert record.description.implementations == ()


def test_build_prefers_a_step_yaml_over_a_template_beside_it(
    tmp_path: Path,
) -> None:
    _step(tmp_path)
    # The directory holds both forms: the step.yaml (naming another step)
    # is read and the template (naming this one) is ignored.
    _implementation(tmp_path, "both", implements="eval/other@1")
    _implementation(
        tmp_path,
        "both",
        environments={"Skypilot": {"subtypes": ["slurm"]}},
        template=True,
    )
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert record.description.implementations == ()


def test_verify_step_tree_matches(tmp_path: Path) -> None:
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    verify_step_tree(tmp_path, record)


def test_verify_step_tree_refuses_tampered_tree(tmp_path: Path) -> None:
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    (tmp_path / "eval/unitxt" / "main.py").write_text(
        "print('tampered')\n", encoding="utf-8"
    )
    with pytest.raises(ReleaseError, match="content hash mismatch"):
        verify_step_tree(tmp_path, record)


def test_verify_step_tree_refuses_an_excluded_name_in_the_step_dir(
    tmp_path: Path,
) -> None:
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    # The content hash skips this name, so the hash still matches; the tree
    # is refused because the hash does not cover what it carries.
    cache = tmp_path / "eval/unitxt" / "__pycache__"
    cache.mkdir()
    (cache / "helper.cpython-311.pyc").write_bytes(b"\x00bytecode")
    with pytest.raises(ReleaseError, match="__pycache__"):
        verify_step_tree(tmp_path, record)


def test_verify_step_tree_refuses_an_excluded_name_in_a_shared_path(
    tmp_path: Path,
) -> None:
    _step(tmp_path, definition=_definition_with_shared(["common"]))
    common = tmp_path / "common"
    common.mkdir()
    (common / "lib.sh").write_text("echo shared\n", encoding="utf-8")
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    cache = common / "__pycache__"
    cache.mkdir()
    (cache / "helper.cpython-311.pyc").write_bytes(b"\x00bytecode")
    with pytest.raises(ReleaseError, match="__pycache__"):
        verify_step_tree(tmp_path, record)


def test_verify_step_tree_refuses_other_version(tmp_path: Path) -> None:
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    _step(tmp_path, definition=_definition(version="1.0.1"))
    with pytest.raises(ReleaseError, match="names version"):
        verify_step_tree(tmp_path, record)


def test_verify_step_tree_accepts_a_described_step(tmp_path: Path) -> None:
    _step(tmp_path)
    _implementation(
        tmp_path,
        "skypilot",
        environments={"Skypilot": {"subtypes": ["slurm"]}},
        requires=["GPU_TYPE"],
    )
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    verify_step_tree(tmp_path, record)


def test_verify_step_tree_refuses_an_added_implementation(tmp_path: Path) -> None:
    _step(tmp_path)
    _implementation(
        tmp_path, "skypilot", environments={"Skypilot": {"subtypes": ["slurm"]}}
    )
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    _implementation(tmp_path, "bash", environments={"Bash": None})
    with pytest.raises(ReleaseError) as excinfo:
        verify_step_tree(tmp_path, record)
    message = str(excinfo.value)
    assert message.startswith("step description mismatch for step eval/unitxt")
    assert "the tree has an implementation the record does not list: 'bash'" in message


def test_verify_step_tree_refuses_a_removed_implementation(tmp_path: Path) -> None:
    _step(tmp_path)
    _implementation(
        tmp_path, "skypilot", environments={"Skypilot": {"subtypes": ["slurm"]}}
    )
    _implementation(tmp_path, "bash", environments={"Bash": None})
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    shutil.rmtree(tmp_path / "eval/unitxt/bash")
    with pytest.raises(ReleaseError) as excinfo:
        verify_step_tree(tmp_path, record)
    message = str(excinfo.value)
    assert message.startswith("step description mismatch for step eval/unitxt")
    assert "the record lists an implementation the tree lacks: 'bash'" in message


def test_verify_step_tree_refuses_a_changed_environment(tmp_path: Path) -> None:
    _step(tmp_path)
    _implementation(
        tmp_path, "skypilot", environments={"Skypilot": {"subtypes": ["slurm"]}}
    )
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    _implementation(
        tmp_path,
        "skypilot",
        environments={"Skypilot": {"subtypes": ["slurm", "kubernetes"]}},
    )
    with pytest.raises(ReleaseError) as excinfo:
        verify_step_tree(tmp_path, record)
    message = str(excinfo.value)
    assert message.startswith("step description mismatch for step eval/unitxt")
    assert "implementation 'skypilot' declares different environments" in message
    assert "the record says {Skypilot: [slurm]}" in message
    assert "the tree says {Skypilot: [slurm, kubernetes]}" in message


def test_verify_step_tree_names_both_sides_of_a_subtype_mismatch(
    tmp_path: Path,
) -> None:
    _step(tmp_path)
    _implementation(
        tmp_path,
        "multi",
        environments={"K8s": None, "Skypilot": {"subtypes": ["slurm"]}},
    )
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    _implementation(
        tmp_path,
        "multi",
        environments={
            "K8s": {"subtypes": ["gated"]},
            "Skypilot": {"subtypes": ["aws"]},
        },
    )
    with pytest.raises(ReleaseError) as excinfo:
        verify_step_tree(tmp_path, record)
    message = str(excinfo.value)
    assert message.startswith("step description mismatch for step eval/unitxt")
    # Both sides are rendered in full, classes sorted, so the reader sees
    # every class and subtype that differs.
    assert "the record says {K8s: [], Skypilot: [slurm]}" in message
    assert "the tree says {K8s: [gated], Skypilot: [aws]}" in message


def test_verify_step_tree_refuses_changed_variables(tmp_path: Path) -> None:
    _step(tmp_path)
    _implementation(tmp_path, "skypilot", requires=["GPU_TYPE"])
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    _implementation(tmp_path, "skypilot", requires=["GPU_TYPE", "CPU_PARTITION"])
    with pytest.raises(ReleaseError) as excinfo:
        verify_step_tree(tmp_path, record)
    message = str(excinfo.value)
    assert message.startswith("step description mismatch for step eval/unitxt")
    assert (
        "implementation 'skypilot' requires different environment variables" in message
    )


def test_verify_step_tree_refuses_a_changed_contract(tmp_path: Path) -> None:
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    _step(tmp_path, definition=_definition(version="1.0.0", extra_field=True))
    with pytest.raises(ReleaseError) as excinfo:
        verify_step_tree(tmp_path, record)
    message = str(excinfo.value)
    assert message.startswith("step description mismatch for step eval/unitxt")
    assert "the contract differs" in message
    assert "adds optional config field `batch`" in message


def test_sign_and_verify_step_release(tmp_path: Path) -> None:
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    private, public = tmp_path / "k.pem", tmp_path / "k.pub"
    generate_keypair(private, public)
    signature = sign_step_release(record, private.read_bytes())
    verified = verify_step_release(
        record.to_canonical_json(), signature, public.read_bytes(), tmp_path
    )
    assert verified == record


def test_verify_step_release_refuses_wrong_key(tmp_path: Path) -> None:
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    private, public = tmp_path / "k.pem", tmp_path / "k.pub"
    other_private, other_public = tmp_path / "o.pem", tmp_path / "o.pub"
    generate_keypair(private, public)
    generate_keypair(other_private, other_public)
    signature = sign_step_release(record, other_private.read_bytes())
    with pytest.raises(SignatureError, match="verification failed"):
        verify_step_release(
            record.to_canonical_json(), signature, public.read_bytes(), tmp_path
        )


def test_verify_step_release_refuses_tampered_record(tmp_path: Path) -> None:
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    private, public = tmp_path / "k.pem", tmp_path / "k.pub"
    generate_keypair(private, public)
    signature = sign_step_release(record, private.read_bytes())
    tampered = _record(
        version="9.9.9", content_hash=record.content_hash
    ).to_canonical_json()
    with pytest.raises(SignatureError):
        verify_step_release(tampered, signature, public.read_bytes(), tmp_path)


def test_verify_step_release_requires_the_canonical_form(tmp_path: Path) -> None:
    """A valid signature must imply the record's canonical byte form.

    A semantically equal record, encoded differently (spacing) and signed
    as such by the legitimate key, verifies as a signature but is refused:
    two byte-different spellings of one record must never both be accepted.
    """
    _step(tmp_path)
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    private, public = tmp_path / "k.pem", tmp_path / "k.pub"
    generate_keypair(private, public)
    malleable = json.dumps(
        json.loads(record.to_canonical_json()), separators=(", ", ": ")
    ).encode("utf-8")
    assert malleable != record.to_canonical_json()
    signature = sign_blob(malleable, private.read_bytes())
    with pytest.raises(ReleaseError, match="canonical form"):
        verify_step_release(malleable, signature, public.read_bytes(), tmp_path)


def test_definition_from_yaml() -> None:
    defn = definition_from_yaml(_definition(), "tag:eval/unitxt/definition.yaml")
    assert defn.name == "eval/unitxt"
    assert defn.version == "1.0.0"


def test_definition_from_yaml_rejects_bad_yaml() -> None:
    with pytest.raises(ReleaseError, match="invalid YAML"):
        definition_from_yaml("name: [unclosed\n", "tag:x")
    with pytest.raises(ReleaseError, match="unknown key"):
        definition_from_yaml("name: 1\nextra: x\n", "tag:x")


# ---------------------------------------------------------------------------
# implementation order (duplicates and sorting)
# ---------------------------------------------------------------------------


def test_record_from_json_rejects_duplicate_implementation_dirs() -> None:
    implementation = _impl("bash")
    record = _record(
        description=_description(implementations=(implementation, implementation))
    )
    with pytest.raises(
        ReleaseError,
        match=r"implementations\[1\]\.dir: must come after 'bash' "
        r"\(sorted by dir, no duplicates\)",
    ):
        StepReleaseRecord.from_json(record.to_canonical_json())


def test_record_from_json_rejects_reversed_implementation_dirs() -> None:
    record = _record(
        description=_description(
            implementations=(_impl("skypilot"), _impl("bash")),
        )
    )
    with pytest.raises(
        ReleaseError,
        match=r"implementations\[1\]\.dir: must come after 'skypilot'",
    ):
        StepReleaseRecord.from_json(record.to_canonical_json())


def test_description_mismatch_reports_a_duplicate_dir() -> None:
    actual = _description(implementations=(_impl("bash"), _impl("skypilot")))
    recorded = _description(implementations=(_impl("bash"), _impl("bash")))
    mismatch = _description_mismatch(recorded, actual)
    assert mismatch is not None
    assert "lists implementation 'bash' more than once" in mismatch


def test_description_mismatch_reports_a_different_order() -> None:
    actual = _description(implementations=(_impl("bash"), _impl("skypilot")))
    recorded = _description(implementations=(_impl("skypilot"), _impl("bash")))
    mismatch = _description_mismatch(recorded, actual)
    assert mismatch is not None
    assert "different order" in mismatch
    assert "['skypilot', 'bash']" in mismatch
    assert "['bash', 'skypilot']" in mismatch


def test_build_sorts_implementations_by_dir(tmp_path: Path) -> None:
    _step(tmp_path)
    # Created out of order on purpose: the description must be sorted by dir.
    _implementation(tmp_path, "zulu")
    _implementation(tmp_path, "alpha")
    _implementation(tmp_path, "mike")
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert [impl.dir for impl in record.description.implementations] == [
        "alpha",
        "mike",
        "zulu",
    ]


# ---------------------------------------------------------------------------
# an implementation the record cannot describe
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,match",
    [
        (
            "name: unitxt\nimplements: eval/unitxt@1\nenvironment_configs: nope\n",
            "environment_configs: must be a mapping",
        ),
        (
            "name: unitxt\nimplements: eval/unitxt@1\n"
            "environment_configs:\n  1: {}\n",
            "class name 1 must be a non-empty string",
        ),
        (
            "name: unitxt\nimplements: eval/unitxt@1\n"
            "environment_configs:\n  Skypilot:\n    subtypes: 5\n",
            "subtypes: must be absent, null, a string, or a list of strings",
        ),
        (
            "name: unitxt\nimplements: eval/unitxt@1\n"
            "environment_configs:\n  Skypilot:\n    subtypes: [slurm, 1]\n",
            "subtypes: must be absent, null, a string, or a list of strings",
        ),
        (
            "name: unitxt\nimplements: eval/unitxt@1\n"
            "environment_configs:\n  Skypilot: kubernetes\n",
            "environment_configs\\['Skypilot'\\]: must be a mapping or null",
        ),
        (
            "name: unitxt\nimplements: eval/unitxt@1\n"
            "requires_environment_variables: GPU_TYPE\n",
            "requires_environment_variables: must be a list of strings",
        ),
        (
            "name: unitxt\nimplements: eval/unitxt@1\n"
            "requires_environment_variables: [GPU_TYPE, 1]\n",
            "requires_environment_variables: must be a list of strings",
        ),
    ],
)
def test_build_refuses_an_implementation_it_cannot_describe(
    tmp_path: Path, text: str, match: str
) -> None:
    _step(tmp_path)
    path = _raw_implementation(tmp_path, "impl", text)
    with pytest.raises(ReleaseError, match=match) as excinfo:
        build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert str(path) in str(excinfo.value)


def test_build_refuses_a_directory_name_the_record_cannot_hold(
    tmp_path: Path,
) -> None:
    _step(tmp_path)
    _raw_implementation(
        tmp_path, "bad\\name", "name: unitxt\nimplements: eval/unitxt@1\n"
    )
    with pytest.raises(ReleaseError) as excinfo:
        build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert repr("bad\\name") in str(excinfo.value)


_DATE_DEFINITION = """\
name: eval/unitxt
major: 1
version: 1.0.0
description: A test step.
config:
  type: object
  properties:
    since:
      type: string
      description: The start date.
      default: 2024-01-01
"""

_INFINITY_DEFINITION = """\
name: eval/unitxt
major: 1
version: 1.0.0
description: A test step.
config:
  type: object
  properties:
    ratio:
      type: number
      description: A ratio.
      default: .inf
"""

_NON_STRING_KEY_DEFINITION = """\
name: eval/unitxt
major: 1
version: 1.0.0
description: A test step.
config:
  type: object
  properties:
    labels:
      type: object
      description: Labels.
      default:
        1: one
"""


@pytest.mark.parametrize(
    "definition,match",
    [
        (
            _DATE_DEFINITION,
            r"step eval/unitxt: config\.properties\.since\.default holds a "
            r"date; quote it so that it is a string",
        ),
        (
            _INFINITY_DEFINITION,
            r"step eval/unitxt: config\.properties\.ratio\.default holds a "
            r"non-finite number",
        ),
        (
            _NON_STRING_KEY_DEFINITION,
            r"step eval/unitxt: config\.properties\.labels\.default holds a "
            r"key that is not a string",
        ),
    ],
)
def test_build_refuses_a_contract_value_that_is_not_json(
    tmp_path: Path, definition: str, match: str
) -> None:
    _step(tmp_path, definition=definition)
    with pytest.raises(ReleaseError, match=match):
        build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)


# ---------------------------------------------------------------------------
# an unusable step.yaml
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "name: [unclosed\n",  # invalid YAML
        "- one\n- two\n",  # a mapping is required
    ],
)
def test_build_refuses_an_unusable_step_yaml(tmp_path: Path, text: str) -> None:
    _step(tmp_path)
    path = _raw_implementation(tmp_path, "broken", text)
    with pytest.raises(ReleaseError) as excinfo:
        build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert str(path) in str(excinfo.value)


def test_build_refuses_a_step_yaml_that_is_not_utf8(tmp_path: Path) -> None:
    _step(tmp_path)
    impl = tmp_path / "eval/unitxt/broken"
    impl.mkdir(parents=True)
    path = impl / "step.yaml"
    path.write_bytes(b"\xff\xfenot utf-8")
    with pytest.raises(ReleaseError) as excinfo:
        build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert str(path) in str(excinfo.value)


def test_find_implementations_skips_an_unusable_step_yaml(tmp_path: Path) -> None:
    _step(tmp_path)
    _raw_implementation(tmp_path, "broken", "name: [unclosed\n")
    assert find_implementations(tmp_path / "eval/unitxt", "eval/unitxt@1") == []


def test_find_implementations_reports_an_unusable_step_yaml(tmp_path: Path) -> None:
    _step(tmp_path)
    path = _raw_implementation(tmp_path, "broken", "name: [unclosed\n")
    messages: list[str] = []
    found = find_implementations(
        tmp_path / "eval/unitxt", "eval/unitxt@1", on_unreadable=messages.append
    )
    assert found == []
    assert len(messages) == 1
    assert str(path) in messages[0]


def test_find_implementations_does_not_report_another_step(tmp_path: Path) -> None:
    _step(tmp_path)
    _implementation(tmp_path, "other", implements="eval/other@1")
    messages: list[str] = []
    found = find_implementations(
        tmp_path / "eval/unitxt", "eval/unitxt@1", on_unreadable=messages.append
    )
    assert found == []
    assert messages == []


# ---------------------------------------------------------------------------
# images
# ---------------------------------------------------------------------------

_OTHER_IMAGE = "localhost:5001/acme/other@sha256:" + "ef" * 32


def test_build_rejects_a_malformed_image(tmp_path: Path) -> None:
    _step(tmp_path)
    with pytest.raises(ReleaseError, match=r"@sha256:<64 lowercase hex"):
        build_step_release_record(
            tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE, images=("ubuntu:latest",)
        )


def test_build_carries_the_image_and_verification_covers_it(tmp_path: Path) -> None:
    _step(tmp_path)
    template = tmp_path / "eval/unitxt/tpl/step-template.yaml"
    template.parent.mkdir(parents=True)
    template.write_text(
        "name: unitxt\n"
        "implements: eval/unitxt@1\n"
        f"docker:\n  image: ${{IMAGE_REF}}\n",
        encoding="utf-8",
    )
    private, public = tmp_path / "k.pem", tmp_path / "k.pub"
    generate_keypair(private, public)
    record = build_step_release_record(
        tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE, images=(_IMAGE,)
    )
    assert record.images == (_IMAGE,)
    signature = sign_step_release(record, private.read_bytes())
    verify_step_release(
        record.to_canonical_json(), signature, public.read_bytes(), tmp_path
    )

    # A different image in the record is a different release: verification
    # renders with the record's images and the content hash covers them.
    changed = replace(record, images=(_OTHER_IMAGE,))
    changed_signature = sign_step_release(changed, private.read_bytes())
    with pytest.raises(ReleaseError, match="content hash mismatch"):
        verify_step_release(
            changed.to_canonical_json(),
            changed_signature,
            public.read_bytes(),
            tmp_path,
        )


# ---------------------------------------------------------------------------
# template includes
# ---------------------------------------------------------------------------


def _include_template(tmp_path: Path, include: str) -> Path:
    """Write a renderable template whose block scalar includes ``include``."""
    template = tmp_path / "eval/unitxt/tpl/step-template.yaml"
    template.parent.mkdir(parents=True)
    template.write_text(
        "name: unitxt\n"
        "implements: eval/unitxt@1\n"
        "notes: |\n"
        f"  {{#- gb-include {include} -#}}\n",
        encoding="utf-8",
    )
    return template


def test_build_allows_an_include_inside_the_step_directory(tmp_path: Path) -> None:
    _step(tmp_path)
    template = _include_template(tmp_path, "helper.txt")
    (template.parent / "helper.txt").write_text("hello\n", encoding="utf-8")
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert [impl.dir for impl in record.description.implementations] == ["tpl"]


def test_build_allows_an_include_listed_in_shared_files(tmp_path: Path) -> None:
    _step(
        tmp_path,
        definition=_definition_with_shared(["common/helper.txt"]),
    )
    template = _include_template(tmp_path, "../../../common/helper.txt")
    shared = tmp_path / "common" / "helper.txt"
    shared.parent.mkdir(parents=True)
    shared.write_text("hello\n", encoding="utf-8")
    record = build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    assert [impl.dir for impl in record.description.implementations] == ["tpl"]


def test_build_refuses_an_include_not_covered_by_shared_files(
    tmp_path: Path,
) -> None:
    _step(tmp_path)
    template = _include_template(tmp_path, "../../../common/helper.txt")
    shared = tmp_path / "common" / "helper.txt"
    shared.parent.mkdir(parents=True)
    shared.write_text("hello\n", encoding="utf-8")
    with pytest.raises(ReleaseError) as excinfo:
        build_step_release_record(tmp_path, "eval/unitxt", _COMMIT, source=_SOURCE)
    message = str(excinfo.value)
    assert str(template) in message
    assert "common/helper.txt" in message
    assert "list it in shared_files" in message
