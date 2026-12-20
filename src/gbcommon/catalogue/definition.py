#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Step definition contracts for the catalogue.

Every step in a catalogue carries a written contract, ``definition.yaml``:
the step's name and major number, a JSON Schema (draft 2020-12) for its
config, and the inputs and outputs it binds. :func:`parse_definition` turns
the parsed YAML into a :class:`StepDefinition`, and :func:`validate_config`
checks a config mapping against the contract's schema.
"""

import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

#: The allowed ``type`` values of an input or output spec. These are the
#: step I/O types the server uses today (gbserver.types.stepconfig
#: .StepIOTypeEnum); gbcommon must not import gbserver, so the values are
#: duplicated here and kept in sync by a unit test.
IO_TYPES: tuple[str, ...] = ("dataset", "fileset", "model", "bucket")

# A step name is [a-z0-9][a-z0-9_-]* segments joined by "/".
_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")

# A step version is semver MAJOR.MINOR.PATCH (no pre-release or build
# parts), without leading zeros in a part: a version has exactly one
# spelling, so no "01.2.3" alias of "1.2.3" can exist.
_SEMVER_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")

_TOP_LEVEL_KEYS = frozenset(
    {
        "name",
        "major",
        "version",
        "description",
        "deprecated",
        "replaced_by",
        "shared_files",
        "config",
        "inputs",
        "outputs",
    }
)
_IO_SPEC_KEYS = frozenset({"type", "required", "description"})


class DefinitionError(ValueError):
    """Raised when a definition.yaml does not follow the contract format."""


@dataclass(frozen=True)
class IOSpec:
    """The specification of one input or output of a step.

    Attributes:
        type: One of :data:`IO_TYPES`.
        required: Whether the input must be bound; defaults to false.
        description: What the input or output is, for step users.
    """

    type: str
    required: bool = False
    description: str = ""


@dataclass(frozen=True)
class StepDefinition:
    """A step's written contract, parsed from a definition.yaml.

    Attributes:
        name: The path-like step name, e.g. ``eval/unitxt``.
        major: The step's major number; changes only on a breaking change.
        version: The step's full version, ``MAJOR.MINOR.PATCH``; its MAJOR
            must equal :attr:`major`.  Optional: the step-release tooling
            requires it, the catalogue code reads it when present.
        description: What the step does, for step users.
        config: The JSON Schema (draft 2020-12, type object) of the config.
        inputs: The step's inputs, by name.
        outputs: The step's outputs, by name.
        deprecated: Whether the step is deprecated.
        replaced_by: The step reference that replaces this step, if any.
        shared_files: Catalogue-relative paths the step reads.
    """

    name: str
    major: int
    description: str
    config: dict[str, Any]
    inputs: dict[str, IOSpec]
    outputs: dict[str, IOSpec]
    version: str | None = None
    deprecated: bool = False
    replaced_by: str | None = None
    shared_files: tuple[str, ...] = ()

    @property
    def ref(self) -> str:
        """The step reference, ``name@major`` (e.g. ``eval/unitxt@1``)."""
        return f"{self.name}@{self.major}"


def _fail(source: str, field: str, message: str) -> NoReturn:
    """Raise a :class:`DefinitionError` naming the source and the field."""
    raise DefinitionError(f"{source}: {field}: {message}")


def _is_valid_name(name: str) -> bool:
    """Return whether name is path-like: [a-z0-9][a-z0-9_-]* segments joined by "/"."""
    return bool(name) and all(_SEGMENT_RE.fullmatch(seg) for seg in name.split("/"))


def _check_refs(node: Any, path: str, source: str) -> None:
    """Reject non-local ``$ref`` anywhere in a config schema.

    The validator cannot resolve remote references, so a definition whose
    config schema carries one would make :func:`validate_config` raise
    instead of returning messages.

    Args:
        node: The schema (or sub-schema) to check.
        path: The dotted path of ``node``, for error messages.
        source: The definition source name for error messages.

    Raises:
        DefinitionError: If a ``$ref`` does not start with ``#``.
    """
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str) and not value.startswith("#"):
                _fail(
                    source, f"{path}.$ref", "only local references (#...) are allowed"
                )
            _check_refs(value, f"{path}.{key}", source)
    elif isinstance(node, list):
        for item in node:
            _check_refs(item, path, source)


def _check_descriptions(schema: dict[str, Any], path: str, source: str) -> None:
    """Require a description on every (nested) property of an object schema.

    Args:
        schema: The JSON Schema whose ``properties`` to check.
        path: The dotted path of ``schema`` for error messages.
        source: The definition source name for error messages.

    Raises:
        DefinitionError: If any property lacks a description.
    """
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    for name, sub in properties.items():
        field = f"{path}.properties.{name}"
        described = isinstance(sub, dict) and isinstance(sub.get("description"), str)
        if not described or not sub["description"].strip():
            _fail(source, field, "missing description")
        _check_descriptions(sub, field, source)


def _parse_io(section: str, value: Any, source: str) -> dict[str, IOSpec]:
    """Parse the ``inputs`` or ``outputs`` mapping of a definition.

    Args:
        section: ``"inputs"`` or ``"outputs"``, for error messages.
        value: The parsed YAML value of the section.
        source: The definition source name for error messages.

    Returns:
        The input or output specs, by name.

    Raises:
        DefinitionError: If the section does not follow the format.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        _fail(source, section, "must be a mapping of name to spec")
    specs: dict[str, IOSpec] = {}
    for name, spec in value.items():
        if not isinstance(name, str) or not name:
            _fail(source, section, "names must be non-empty strings")
        if not isinstance(spec, dict):
            _fail(source, f"{section}.{name}", "expected a mapping")
        unknown = set(spec) - _IO_SPEC_KEYS
        if unknown:
            _fail(source, f"{section}.{name}", f"unknown key {sorted(unknown)[0]!r}")
        if "type" not in spec:
            _fail(source, f"{section}.{name}.type", "missing")
        io_type = spec["type"]
        if io_type not in IO_TYPES:
            _fail(
                source,
                f"{section}.{name}.type",
                f"must be one of {', '.join(IO_TYPES)}",
            )
        required = spec.get("required", False)
        if not isinstance(required, bool):
            _fail(source, f"{section}.{name}.required", "must be a boolean")
        description = spec.get("description", "")
        if not isinstance(description, str):
            _fail(source, f"{section}.{name}.description", "must be a string")
        specs[name] = IOSpec(type=io_type, required=required, description=description)
    return specs


def parse_definition(
    data: dict[str, Any], source: str = "<definition>"
) -> StepDefinition:
    """Parse and validate a step definition.

    Args:
        data: The parsed definition.yaml mapping.
        source: The name of the source file, used in error messages.

    Returns:
        The parsed definition.

    Raises:
        DefinitionError: If ``data`` does not follow the definition format.
    """
    if not isinstance(data, dict):
        _fail(source, "definition", "expected a mapping")
    unknown = set(data) - _TOP_LEVEL_KEYS
    if unknown:
        _fail(source, sorted(unknown)[0], "unknown key")

    if "name" not in data:
        _fail(source, "name", "missing")
    name = data["name"]
    if not isinstance(name, str) or not _is_valid_name(name):
        _fail(source, "name", "must be '/'-joined segments of [a-z0-9][a-z0-9_-]*")

    if "major" not in data:
        _fail(source, "major", "missing")
    major = data["major"]
    if isinstance(major, bool) or not isinstance(major, int) or major < 1:
        _fail(source, "major", "must be an integer >= 1")

    version = data.get("version")
    # An absent version is fine (the catalogue code reads it optionally); an
    # explicit ``version: null`` is a mistake, so validate whenever the key
    # is present.
    if "version" in data:
        if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
            _fail(source, "version", "must be MAJOR.MINOR.PATCH")
        version_major = int(version.split(".", 1)[0])
        if version_major != major:
            _fail(
                source,
                "version",
                f"major {version_major} differs from the major field {major}",
            )

    if "description" not in data:
        _fail(source, "description", "missing")
    description = data["description"]
    if not isinstance(description, str):
        _fail(source, "description", "must be a string")

    deprecated = data.get("deprecated", False)
    if not isinstance(deprecated, bool):
        _fail(source, "deprecated", "must be a boolean")

    replaced_by = data.get("replaced_by")
    if replaced_by is not None:
        if not deprecated:
            _fail(source, "replaced_by", "only allowed when deprecated is true")
        if not isinstance(replaced_by, str) or not replaced_by:
            _fail(source, "replaced_by", "must be a non-empty step reference")

    shared_files_value = data.get("shared_files")
    if shared_files_value is None:
        shared_files_value = []
    if not isinstance(shared_files_value, list) or not all(
        isinstance(entry, str) and entry for entry in shared_files_value
    ):
        _fail(source, "shared_files", "must be a list of catalogue-relative paths")
    shared_files = tuple(shared_files_value)

    if "config" not in data:
        _fail(source, "config", "missing")
    config = data["config"]
    if not isinstance(config, dict) or config.get("type") != "object":
        _fail(source, "config", "must be a JSON Schema of type object")
    try:
        Draft202012Validator.check_schema(config)
    except SchemaError as err:
        raise DefinitionError(
            f"{source}: config: invalid JSON Schema: {err.message}"
        ) from err
    _check_refs(config, "config", source)
    _check_descriptions(config, "config", source)

    inputs = _parse_io("inputs", data.get("inputs"), source)
    outputs = _parse_io("outputs", data.get("outputs"), source)

    return StepDefinition(
        name=name,
        major=major,
        version=version,
        description=description,
        config=config,
        inputs=inputs,
        outputs=outputs,
        deprecated=deprecated,
        replaced_by=replaced_by,
        shared_files=shared_files,
    )


def load_definition(path: Path) -> StepDefinition:
    """Load and parse the definition.yaml at ``path``.

    Args:
        path: The definition.yaml file to load.

    Returns:
        The parsed definition.

    Raises:
        DefinitionError: If the file cannot be decoded or parsed as YAML, or
            does not follow the definition format.
        OSError: If the file cannot be read.
    """
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except UnicodeDecodeError as err:
        raise DefinitionError(f"{path}: not valid UTF-8: {err}") from err
    except yaml.YAMLError as err:
        raise DefinitionError(f"{path}: invalid YAML: {err}") from err
    return parse_definition(data, source=str(path))


def _dotted(*parts: Any) -> str:
    """Join path elements into a dotted field path."""
    return ".".join(str(part) for part in parts if str(part))


def _unknown_keys(error: ValidationError) -> list[str]:
    """Return the property names an additionalProperties error rejects."""
    instance = getattr(error, "instance", None)
    schema = getattr(error, "schema", None)
    if not isinstance(instance, dict) or not isinstance(schema, dict):
        return []
    known = set(schema.get("properties", {}) or {})
    for pattern in schema.get("patternProperties", {}) or {}:
        if isinstance(pattern, str):
            known |= {key for key in instance if re.search(pattern, key)}
    return sorted(set(instance) - known)


def _missing_keys(error: ValidationError) -> list[str]:
    """Return the property names a required error reports as missing."""
    instance = getattr(error, "instance", None)
    schema = getattr(error, "schema", None)
    if isinstance(instance, dict) and isinstance(schema, dict):
        required_names = schema.get("required") or []
        missing = [name for name in required_names if name not in instance]
        if missing:
            return missing
    match = re.match(r"'(.*)' is a required property", error.message or "")
    return [match.group(1)] if match else []


def _apply_defaults(schema: Any, instance: Any) -> None:
    """Fill missing properties that declare a JSON Schema ``default``.

    Walks ``schema``'s ``properties`` alongside ``instance`` (a mapping), adding
    a deep copy of each absent property's default, then recurses into the
    property's own schema. Only mappings are touched; arrays and scalars are
    left as they are. Mutates ``instance`` in place.

    Args:
        schema: The (sub)schema whose ``properties`` to apply.
        instance: The config value at that schema position.
    """
    if not isinstance(schema, dict) or not isinstance(instance, dict):
        return
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    for name, subschema in properties.items():
        if not isinstance(subschema, dict):
            continue
        if name not in instance and "default" in subschema:
            instance[name] = deepcopy(subschema["default"])
        if name in instance:
            _apply_defaults(subschema, instance[name])


def _quoted_value_hint(error: ValidationError) -> str:
    """A hint for a string that would validate once read as YAML, else "".

    A build parameter written in quotes (``limit: "$${LIMIT}"``) is rendered
    into the string ``"20"``, which fails a ``type: integer`` field; the same
    parameter without quotes becomes the integer 20.
    """
    if error.validator != "type" or not isinstance(error.instance, str):
        return ""
    try:
        value = yaml.safe_load(error.instance)
    except yaml.YAMLError:
        return ""
    if isinstance(value, str) or value is None:
        return ""
    try:
        if not Draft202012Validator(error.schema).is_valid(value):
            return ""
    except Exception:  # pylint: disable=broad-except
        return ""
    return (
        f'the value is the string "{error.instance}"; remove the quotes '
        "around the parameter in build.yaml"
    )


def validate_config(defn: StepDefinition, config: dict[str, Any]) -> list[str]:
    """Validate a config mapping against a definition's config schema.

    Defaults declared by the schema are applied to ``config`` in place first
    (missing properties only), so the caller's mapping becomes the effective
    config on success.

    Args:
        defn: The step definition whose config schema to validate against.
        config: The config mapping to validate; defaults are added to it.

    Returns:
        The error messages, empty when the config is valid. Each message
        names the field path and the step ref. A validator failure (e.g. an
        unresolvable local ``$ref``) is returned as a message, not raised.
    """
    _apply_defaults(defn.config, config)
    try:
        validator = Draft202012Validator(defn.config)
        errors = sorted(
            validator.iter_errors(config),
            key=lambda err: [str(part) for part in err.absolute_path],
        )
    except Exception as err:  # never raise out of validate_config
        return [f"`config` in `{defn.ref}`: {err}"]
    messages: list[str] = []
    for error in errors:
        if error.validator == "additionalProperties":
            keys = _unknown_keys(error)
            if keys:
                for key in keys:
                    location = _dotted(*error.absolute_path, key)
                    messages.append(f"unknown field `{location}` in `{defn.ref}`")
            else:
                messages.append(f"`config` in `{defn.ref}`: {error.message}")
        elif error.validator == "required":
            keys = _missing_keys(error)
            if keys:
                for key in keys:
                    location = _dotted("config", *error.absolute_path, key)
                    messages.append(
                        f"`{location}` in `{defn.ref}`: required field missing"
                    )
            else:
                messages.append(f"`config` in `{defn.ref}`: {error.message}")
        else:
            location = _dotted("config", *error.absolute_path)
            message = f"`{location}` in `{defn.ref}`: {error.message}"
            hint = _quoted_value_hint(error)
            messages.append(f"{message}; {hint}" if hint else message)
    return messages
