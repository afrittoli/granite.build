#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Release records for a single step.

A step is released on its own, at its own version, from a git repository
that may hold many steps.  A release is one commit plus the step's content
hash, signed as canonical JSON (:class:`StepReleaseRecord`); the release is
identified in the repo by an annotated git tag, ``<step>/v<version>``
(:func:`tag_for`).

The record also carries a description of the step
(:class:`StepDescription`): its contract (the config schema, inputs and
outputs of its definition) and its implementations with the environment
classes they declare.  A recipe author, or a tool that composes recipes,
reads which environments a step supports from the record alone, without
fetching the step tree.  The description is derived from the step tree at
release time and derived again, and compared, whenever the record is
verified against a tree (:func:`verify_step_tree`).

The version a release may carry is checked against the previous release of
the same step: :func:`required_bump` classifies the contract change between
the two definitions (via :mod:`gbcommon.catalogue.contractdiff`) as a major,
minor or patch bump, and :func:`check_bump` refuses a version whose bump is
lower than the contract requires.  A higher bump is allowed.
"""

from __future__ import annotations

import datetime
import fnmatch
import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import yaml

from gbcommon.catalogue.contenthash import (
    DEFAULT_EXCLUDES,
    ContentHashError,
    step_content_hash,
)
from gbcommon.catalogue.contractdiff import ContractDiff, Severity, diff_definitions
from gbcommon.catalogue.definition import (
    IO_TYPES,
    DefinitionError,
    IOSpec,
    StepDefinition,
    load_definition,
    parse_definition,
)
from gbcommon.catalogue.implementations import Implementation, find_implementations
from gbcommon.catalogue.release import ReleaseError
from gbcommon.catalogue.signing import sign_blob, verify_blob
from gbcommon.catalogue.source import canonical_source
from gbcommon.catalogue.steptemplate import included_files

STEP_RELEASE_SCHEMA = "gb-step-release/v1"

# No leading zeros: each numeric part is 0 or a number that does not start
# with 0, so a version has exactly one spelling (no "01.2.3" alias of
# "1.2.3" that string comparisons or tag lookups could miss).
_SEMVER_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_CONTENT_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}")
_IMAGE_REFERENCE_RE = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
_STEP_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")

_RECORD_KEYS = frozenset(
    {
        "schema",
        "step",
        "version",
        "source",
        "commit",
        "dir",
        "content_hash",
        "images",
        "description",
    }
)
_DESCRIPTION_KEYS = frozenset({"contract", "implementations"})
_CONTRACT_KEYS = frozenset({"config", "inputs", "outputs"})
_DESCRIPTION_IO_KEYS = frozenset({"type", "required", "description"})
_IMPLEMENTATION_KEYS = frozenset(
    {"dir", "environments", "requires_environment_variables"}
)

#: The release bump levels, ordered.
_BUMP_LEVELS = {"patch": 1, "minor": 2, "major": 3}


def parse_version(version: str) -> tuple[int, int, int]:
    """Parse a ``MAJOR.MINOR.PATCH`` version into its numeric parts.

    Args:
        version: The version string.

    Returns:
        ``(major, minor, patch)``.

    Raises:
        ReleaseError: If ``version`` is not ``MAJOR.MINOR.PATCH``.
    """
    if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
        raise ReleaseError(f"version must be MAJOR.MINOR.PATCH: {version!r}")
    parts = tuple(int(part) for part in version.split("."))
    return parts[0], parts[1], parts[2]  # type: ignore[return-value]


def bump_of(old_version: str, new_version: str) -> str:
    """Return the bump from ``old_version`` to ``new_version``.

    Args:
        old_version: The previous release's version.
        new_version: The version being released.

    Returns:
        ``"major"``, ``"minor"`` or ``"patch"``.

    Raises:
        ReleaseError: If ``new_version`` is not higher than ``old_version``.
    """
    old, new = parse_version(old_version), parse_version(new_version)
    if new <= old:
        raise ReleaseError(
            f"version {new_version} is not higher than the previous "
            f"release {old_version}"
        )
    if new[0] != old[0]:
        return "major"
    if new[1] != old[1]:
        return "minor"
    return "patch"


def tag_for(step: str, version: str) -> str:
    """Return the release tag of ``step`` at ``version``.

    Args:
        step: The path-like step name, e.g. ``eval/unitxt``.
        version: The step's ``MAJOR.MINOR.PATCH`` version.

    Returns:
        ``<step>/v<version>``, e.g. ``eval/unitxt/v2.3.0``.

    Raises:
        ReleaseError: If the step name or version is malformed.
    """
    if not _is_step_name(step):
        raise ReleaseError(
            f"step name must be '/'-joined segments of [a-z0-9][a-z0-9_-]*: {step!r}"
        )
    parse_version(version)
    return f"{step}/v{version}"


def parse_tag(tag: str) -> tuple[str, str] | None:
    """Parse a release tag into ``(step, version)``.

    Args:
        tag: A git tag name, e.g. ``eval/unitxt/v2.3.0``.

    Returns:
        The step name and version, or None when ``tag`` is not a step
        release tag: its last segment must be ``v`` plus a semver version
        and the rest must be a valid step name.
    """
    if not isinstance(tag, str) or "/" not in tag:
        return None
    step, _, last = tag.rpartition("/")
    if not last.startswith("v"):
        return None
    version = last[1:]
    if not _SEMVER_RE.fullmatch(version) or not _is_step_name(step):
        return None
    return step, version


def required_bump(old: StepDefinition, new: StepDefinition) -> str:
    """Return the release bump the contract change from ``old`` to ``new`` requires.

    A breaking change requires a major bump, a compatible addition a minor
    bump, anything else (no change, or a behaviour change with an unchanged
    contract) a patch bump.  A change of the step's major number is itself a
    major bump.

    Args:
        old: The previous release's definition.
        new: The definition being released.

    Returns:
        ``"major"``, ``"minor"`` or ``"patch"``.

    Raises:
        ValueError: If the definitions are of different steps.
    """
    if old.name != new.name:
        raise ValueError(
            f"cannot compare steps with different names: {old.name!r} and {new.name!r}"
        )
    if old.major != new.major:
        return "major"
    severity = diff_definitions(old, new).severity
    if severity >= Severity.BREAKING:
        return "major"
    # Only a compatible addition is a minor bump: a behaviour change
    # (contractdiff's BEHAVIOUR, e.g. a changed default) is a patch bump.
    if severity is Severity.ADDITIVE:
        return "minor"
    return "patch"


def check_bump(
    old_version: str,
    new_version: str,
    required: str,
    changes: ContractDiff | None = None,
) -> None:
    """Check that ``new_version`` is at least the bump ``required``.

    Args:
        old_version: The previous release's version.
        new_version: The version being released.
        required: The required bump, from :func:`required_bump`.
        changes: The contract diff the requirement was computed from, included
            in the error message.

    Raises:
        ReleaseError: If ``required`` is not a bump name, ``new_version`` is
            not higher than ``old_version``, or the bump from ``old_version``
            to ``new_version`` is lower than ``required``.  The message names
            the required bump and the contract changes.
    """
    if required not in _BUMP_LEVELS:
        raise ReleaseError(
            f"required bump must be one of {', '.join(_BUMP_LEVELS)}: {required!r}"
        )
    actual = bump_of(old_version, new_version)
    if _BUMP_LEVELS[actual] < _BUMP_LEVELS[required]:
        message = (
            f"version {new_version} is a {actual} bump but the change requires "
            f"a {required} bump ({old_version} -> {new_version})"
        )
        if changes is not None and changes.changes:
            listed = "; ".join(
                change.message
                for change in sorted(changes.changes, key=lambda c: c.path)
            )
            message = f"{message}: {listed}"
        raise ReleaseError(message)


@dataclass(frozen=True)
class ContractDescription:
    """The contract part of a step description.

    Attributes:
        config: The definition's config JSON Schema, as parsed.
        inputs: The definition's inputs, by name.
        outputs: The definition's outputs, by name.
    """

    config: dict[str, Any]
    inputs: dict[str, IOSpec]
    outputs: dict[str, IOSpec]


@dataclass(frozen=True)
class ImplementationDescription:
    """One implementation of a step, as its release record describes it.

    Attributes:
        dir: The implementation's directory name under the step directory.
        environments: The environment classes the implementation declares,
            each mapped to its list of subtypes; an empty list means every
            subtype.
        requires_environment_variables: The environment variables the
            implementation requires, sorted.
    """

    dir: str
    environments: dict[str, tuple[str, ...]]
    requires_environment_variables: tuple[str, ...]


@dataclass(frozen=True)
class StepDescription:
    """A compact description of a step, carried by its release record.

    Attributes:
        contract: The step's contract (config schema, inputs, outputs).
        implementations: The step's implementations, sorted by ``dir``.
    """

    contract: ContractDescription
    implementations: tuple[ImplementationDescription, ...]


@dataclass(frozen=True)
class StepReleaseRecord:
    """One step's release: the commit and content hash it was cut at.

    Attributes:
        step: The step name, e.g. ``eval/unitxt``.
        version: The step's ``MAJOR.MINOR.PATCH`` version.
        source: The canonical git URI of the repo the release was cut from.
        commit: The 40-character lowercase hex git commit being released.
        dir: The step directory, relative to the repository root (POSIX).
        content_hash: ``sha256:<64 hex>`` over the step tree, shared files
            included.
        images: Image references by digest used by the step.
        description: The step's description (:class:`StepDescription`),
            derived from the step tree the release was cut from.
    """

    step: str
    version: str
    source: str
    commit: str
    dir: str
    content_hash: str
    images: tuple[str, ...]
    description: StepDescription

    def to_canonical_json(self) -> bytes:
        """Return the canonical JSON encoding of this record.

        Keys are sorted and separators are compact, so the bytes depend only
        on the record's content.

        Returns:
            The UTF-8 encoded canonical JSON.
        """
        obj: dict[str, Any] = {
            "schema": STEP_RELEASE_SCHEMA,
            "step": self.step,
            "version": self.version,
            "source": self.source,
            "commit": self.commit,
            "dir": self.dir,
            "content_hash": self.content_hash,
            "images": list(self.images),
            "description": _description_json(self.description),
        }
        return json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")

    @classmethod
    def from_json(cls, data: bytes) -> StepReleaseRecord:
        """Parse and validate a step release record from its JSON encoding.

        Args:
            data: The UTF-8 encoded JSON record.

        Returns:
            The validated record.

        Raises:
            ReleaseError: If the bytes are not valid JSON or any field does
                not follow the step release record format.
        """
        try:
            text = bytes(data).decode("utf-8")
        except (TypeError, UnicodeDecodeError) as exc:
            raise ReleaseError(
                f"step release record is not valid UTF-8: {exc}"
            ) from exc
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise ReleaseError(f"step release record is not valid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise ReleaseError("step release record: expected a JSON object")
        if obj.get("schema") != STEP_RELEASE_SCHEMA:
            raise ReleaseError(
                f"step release record: schema must be {STEP_RELEASE_SCHEMA!r}"
            )
        unknown = set(obj) - _RECORD_KEYS
        if unknown:
            raise ReleaseError(
                f"step release record: unknown key {sorted(unknown, key=str)[0]!r}"
            )
        missing = _RECORD_KEYS - set(obj)
        if missing:
            raise ReleaseError(
                f"step release record: missing key {sorted(missing)[0]!r}"
            )
        step = obj["step"]
        if not isinstance(step, str) or not _is_step_name(step):
            raise ReleaseError(
                "step release record: step: must be '/'-joined segments of "
                "[a-z0-9][a-z0-9_-]*"
            )
        version = obj["version"]
        if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
            raise ReleaseError(
                "step release record: version: must be MAJOR.MINOR.PATCH"
            )
        source = obj["source"]
        if not isinstance(source, str) or not source:
            raise ReleaseError(
                "step release record: source: must be a non-empty string"
            )
        try:
            canonical = canonical_source(source)
        except ValueError as exc:
            raise ReleaseError(f"step release record: source: {exc}") from exc
        if canonical != source:
            raise ReleaseError(
                f"step release record: source: must be canonical "
                f"({canonical!r}, not {source!r})"
            )
        commit = obj["commit"]
        if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
            raise ReleaseError(
                "step release record: commit: must be 40 lowercase hex characters"
            )
        directory = obj["dir"]
        if not isinstance(directory, str) or not _is_step_dir(directory):
            raise ReleaseError(
                "step release record: dir: must be a relative POSIX path "
                "without '..', backslashes or a leading ':'"
            )
        content_hash = obj["content_hash"]
        if not isinstance(content_hash, str) or not _CONTENT_HASH_RE.fullmatch(
            content_hash
        ):
            raise ReleaseError(
                "step release record: content_hash: must be 'sha256:' plus "
                "64 lowercase hex"
            )
        images_value = obj["images"]
        if not isinstance(images_value, list) or not all(
            isinstance(image, str) for image in images_value
        ):
            raise ReleaseError("step release record: images: must be a list of strings")
        for image in images_value:
            if not _IMAGE_REFERENCE_RE.fullmatch(image):
                raise ReleaseError(
                    f"step release record: images: invalid image digest "
                    f"reference {image!r}"
                )
        description = _parse_description(obj["description"])
        return cls(
            step=step,
            version=version,
            source=source,
            commit=commit,
            dir=directory,
            content_hash=content_hash,
            images=tuple(images_value),
            description=description,
        )


def _description_json(description: StepDescription) -> dict[str, Any]:
    """Return the JSON object form of a step description.

    Args:
        description: The description to encode.

    Returns:
        The mapping :meth:`StepReleaseRecord.to_canonical_json` writes as
        the record's ``description`` key.
    """
    return {
        "contract": {
            "config": description.contract.config,
            "inputs": {
                name: {
                    "type": spec.type,
                    "required": spec.required,
                    "description": spec.description,
                }
                for name, spec in description.contract.inputs.items()
            },
            "outputs": {
                name: {
                    "type": spec.type,
                    "required": spec.required,
                    "description": spec.description,
                }
                for name, spec in description.contract.outputs.items()
            },
        },
        "implementations": [
            {
                "dir": impl.dir,
                "environments": {
                    name: list(subtypes) for name, subtypes in impl.environments.items()
                },
                "requires_environment_variables": list(
                    impl.requires_environment_variables
                ),
            }
            for impl in description.implementations
        ],
    }


def _parse_description(value: Any) -> StepDescription:
    """Parse and validate the record's ``description`` value.

    Args:
        value: The parsed JSON value of the ``description`` key.

    Returns:
        The validated description.

    Raises:
        ReleaseError: If the value does not follow the description format;
            the message names the path of the offending part.
    """
    if not isinstance(value, dict):
        raise ReleaseError("step release record: description: must be an object")
    _check_keys(value, _DESCRIPTION_KEYS, "step release record: description")
    contract_value = value["contract"]
    if not isinstance(contract_value, dict):
        raise ReleaseError(
            "step release record: description.contract: must be an object"
        )
    _check_keys(
        contract_value, _CONTRACT_KEYS, "step release record: description.contract"
    )
    config = contract_value["config"]
    if not isinstance(config, dict) or config.get("type") != "object":
        raise ReleaseError(
            "step release record: description.contract.config: must be a "
            "JSON Schema of type object"
        )
    inputs = _parse_description_io("inputs", contract_value["inputs"])
    outputs = _parse_description_io("outputs", contract_value["outputs"])
    implementations_value = value["implementations"]
    if not isinstance(implementations_value, list):
        raise ReleaseError(
            "step release record: description.implementations: must be a list"
        )
    implementations_list: list[ImplementationDescription] = []
    previous_dir: str | None = None
    for index, item in enumerate(implementations_value):
        implementation = _parse_implementation_description(item, index)
        if previous_dir is not None and implementation.dir <= previous_dir:
            raise ReleaseError(
                f"step release record: description.implementations[{index}].dir: "
                f"must come after {previous_dir!r} (sorted by dir, no duplicates)"
            )
        previous_dir = implementation.dir
        implementations_list.append(implementation)
    implementations = tuple(implementations_list)
    return StepDescription(
        contract=ContractDescription(config=config, inputs=inputs, outputs=outputs),
        implementations=implementations,
    )


def _parse_description_io(section: str, value: Any) -> dict[str, IOSpec]:
    """Parse the ``inputs`` or ``outputs`` mapping of a description.

    Args:
        section: ``"inputs"`` or ``"outputs"``, for error messages.
        value: The parsed JSON value of the section.

    Returns:
        The input or output specs, by name.

    Raises:
        ReleaseError: If the section does not follow the format; the message
            names the path of the offending part.
    """
    where = f"step release record: description.contract.{section}"
    if not isinstance(value, dict):
        raise ReleaseError(f"{where}: must be a mapping of name to spec")
    specs: dict[str, IOSpec] = {}
    for name, spec in value.items():
        if not isinstance(name, str) or not name:
            raise ReleaseError(f"{where}: names must be non-empty strings")
        field = f"{where}.{name}"
        if not isinstance(spec, dict):
            raise ReleaseError(f"{field}: must be an object")
        _check_keys(spec, _DESCRIPTION_IO_KEYS, field)
        io_type = spec["type"]
        if io_type not in IO_TYPES:
            raise ReleaseError(f"{field}.type: must be one of {', '.join(IO_TYPES)}")
        required = spec["required"]
        if not isinstance(required, bool):
            raise ReleaseError(f"{field}.required: must be a boolean")
        description = spec["description"]
        if not isinstance(description, str):
            raise ReleaseError(f"{field}.description: must be a string")
        specs[name] = IOSpec(type=io_type, required=required, description=description)
    return specs


def _parse_implementation_description(
    value: Any, index: int
) -> ImplementationDescription:
    """Parse one entry of a description's ``implementations`` list.

    Args:
        value: The parsed JSON value of the entry.
        index: The entry's position in the list, for error messages.

    Returns:
        The validated implementation description.

    Raises:
        ReleaseError: If the entry does not follow the format; the message
            names the path of the offending part.
    """
    where = f"step release record: description.implementations[{index}]"
    if not isinstance(value, dict):
        raise ReleaseError(f"{where}: must be an object")
    _check_keys(value, _IMPLEMENTATION_KEYS, where)
    directory = value["dir"]
    if not _is_implementation_dir(directory):
        raise ReleaseError(f"{where}.dir: must be a directory name")
    environments_value = value["environments"]
    if not isinstance(environments_value, dict):
        raise ReleaseError(
            f"{where}.environments: must map class names to lists of strings"
        )
    environments: dict[str, tuple[str, ...]] = {}
    for name, subtypes in environments_value.items():
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(subtypes, list)
            or not all(isinstance(subtype, str) for subtype in subtypes)
        ):
            raise ReleaseError(
                f"{where}.environments: must map class names to lists of strings"
            )
        environments[name] = tuple(subtypes)
    variables_value = value["requires_environment_variables"]
    if not isinstance(variables_value, list) or not all(
        isinstance(variable, str) for variable in variables_value
    ):
        raise ReleaseError(
            f"{where}.requires_environment_variables: must be a list of strings"
        )
    return ImplementationDescription(
        dir=directory,
        environments=environments,
        requires_environment_variables=tuple(variables_value),
    )


def _check_keys(value: dict, keys: frozenset, where: str) -> None:
    """Refuse unknown or missing keys of a parsed JSON object.

    Args:
        value: The parsed JSON object.
        keys: The keys the object must hold, exactly.
        where: The path of the object, for error messages.

    Raises:
        ReleaseError: If ``value`` holds an unknown key or lacks one.
    """
    unknown = set(value) - keys
    if unknown:
        raise ReleaseError(f"{where}: unknown key {sorted(unknown, key=str)[0]!r}")
    missing = keys - set(value)
    if missing:
        raise ReleaseError(f"{where}: missing key {sorted(missing)[0]!r}")


def _is_implementation_dir(value: Any) -> bool:
    """Return whether ``value`` is a directory name under the step directory."""
    return (
        isinstance(value, str)
        and bool(value)
        and value not in (".", "..")
        and "/" not in value
        and "\\" not in value
    )


def _is_step_name(name: str) -> bool:
    """Return whether ``name`` is '/'-joined ``[a-z0-9][a-z0-9_-]*`` segments."""
    return bool(name) and all(
        _STEP_SEGMENT_RE.fullmatch(segment) for segment in name.split("/")
    )


def _is_step_dir(value: str) -> bool:
    """Return whether ``value`` is a relative POSIX path without ``..``.

    Backslashes are refused outright (a ``\\`` would be a path separator on
    Windows, so ``a\\..\\b`` could escape the repository root there), and so
    is a leading ``:`` (git reads it as pathspec magic, which would make a
    git pathspec name another path than the one read from the filesystem).
    """
    if not value or value == "." or value.startswith("/"):
        return False
    if "\\" in value or value.startswith(":"):
        return False
    return ".." not in value.split("/")


def find_definition_file(repo_root: Path, step_dir: str) -> Path:
    """Return the step's definition file under ``repo_root``.

    A step directory holds ``definition.yaml`` or exactly one
    ``definitions/*.yaml``.

    Args:
        repo_root: The repository root directory.
        step_dir: The step directory, relative to ``repo_root``.

    Returns:
        The path of the definition file.

    Raises:
        ReleaseError: If ``step_dir`` is not a relative path, holds no
            definition, or holds more than one.
    """
    if not _is_step_dir(step_dir):
        raise ReleaseError(
            f"step dir must be a relative POSIX path without '..', backslashes "
            f"or a leading ':': {step_dir!r}"
        )
    root = Path(repo_root)
    candidates: list[Path] = []
    single = root / step_dir / "definition.yaml"
    if single.is_file():
        candidates.append(single)
    definitions_dir = root / step_dir / "definitions"
    if definitions_dir.is_dir():
        candidates.extend(sorted(definitions_dir.glob("*.yaml")))
    if not candidates:
        raise ReleaseError(f"no definition.yaml found in {step_dir!r}")
    if len(candidates) > 1:
        listed = ", ".join(str(path) for path in candidates)
        raise ReleaseError(
            f"{step_dir!r} holds more than one definition ({listed}); a step "
            "release needs exactly one"
        )
    return candidates[0]


def load_step_definition(repo_root: Path, step_dir: str) -> StepDefinition:
    """Load the step's definition from the working tree at ``repo_root``.

    Args:
        repo_root: The repository root directory.
        step_dir: The step directory, relative to ``repo_root``.

    Returns:
        The parsed definition.

    Raises:
        ReleaseError: If no single definition is found or it does not follow
            the definition format.
    """
    path = find_definition_file(repo_root, step_dir)
    try:
        return load_definition(path)
    except (OSError, DefinitionError) as exc:
        raise ReleaseError(f"cannot load step definition: {exc}") from exc


def _implementation_environments(data: dict, path: Path) -> dict[str, tuple[str, ...]]:
    """Read the environment classes an implementation declares.

    The class names are taken exactly as written in the keys of the
    implementation's ``environment_configs``.  The subtypes follow the rules
    step resolution applies (:meth:`SpaceURI._subtype_ok`): a class with no
    entry, a null entry or an empty ``subtypes`` list maps to ``[]`` (every
    subtype), and a scalar ``subtypes`` is read as a one-element list.

    Args:
        data: The parsed ``step.yaml`` of the implementation.
        path: The implementation's file, for error messages.

    Returns:
        The environment classes, each mapped to its list of subtypes.

    Raises:
        ReleaseError: If ``environment_configs`` or an entry's ``subtypes``
            cannot be described; the message names ``path`` and the class.
    """
    configs = data.get("environment_configs")
    if configs is None:
        return {}
    if not isinstance(configs, dict):
        raise ReleaseError(
            f"{path}: environment_configs: must be a mapping of class names "
            "to their settings"
        )
    environments: dict[str, tuple[str, ...]] = {}
    for name, entry in configs.items():
        if not isinstance(name, str) or not name:
            raise ReleaseError(
                f"{path}: environment_configs: class name {name!r} must be a "
                "non-empty string"
            )
        if entry is None:
            environments[name] = ()
            continue
        if not isinstance(entry, dict):
            raise ReleaseError(
                f"{path}: environment_configs[{name!r}]: must be a mapping or null"
            )
        subtypes = entry.get("subtypes")
        if subtypes is None:
            environments[name] = ()
            continue
        if isinstance(subtypes, str):
            subtypes = [subtypes]
        if not isinstance(subtypes, list) or not all(
            isinstance(subtype, str) for subtype in subtypes
        ):
            raise ReleaseError(
                f"{path}: environment_configs[{name!r}].subtypes: must be "
                "absent, null, a string, or a list of strings"
            )
        environments[name] = tuple(subtypes)
    return environments


def _required_environment_variables(data: dict, path: Path) -> tuple[str, ...]:
    """Read the environment variables an implementation requires, sorted.

    Args:
        data: The parsed ``step.yaml`` of the implementation.
        path: The implementation's file, for error messages.

    Returns:
        The ``requires_environment_variables`` list, sorted; ``()`` when the
        key is absent or null.

    Raises:
        ReleaseError: If the value is not a list of strings; the message
            names ``path``.
    """
    value = data.get("requires_environment_variables")
    if value is None:
        return ()
    if not isinstance(value, list) or not all(
        isinstance(variable, str) for variable in value
    ):
        raise ReleaseError(
            f"{path}: requires_environment_variables: must be a list of strings"
        )
    return tuple(sorted(value))


def _json_type_name(value: Any) -> str:
    """Name a value's type for a contract error message."""
    if isinstance(value, datetime.datetime):
        return "timestamp"
    if isinstance(value, datetime.date):
        return "date"
    if isinstance(value, bytes):
        return "bytes value"
    return f"{type(value).__name__} value"


def _check_json_value(value: Any, path: str, step: str) -> None:
    """Refuse a contract value that cannot be encoded as JSON.

    YAML reads an unquoted ``2024-01-01`` as a date and an ``!!binary``
    value as bytes; neither survives :meth:`StepReleaseRecord.to_canonical_json`,
    which would fail with a ``TypeError`` rather than a release error.

    Args:
        value: The parsed contract value.
        path: Its dotted path within the contract, for error messages.
        step: The step name, for error messages.

    Raises:
        ReleaseError: If the value holds anything but a dict with string
            keys, a list, a string, an int, a finite float, a bool or None,
            or a string that does not encode as UTF-8.
    """
    if value is None or isinstance(value, (str, bool, int)):
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ReleaseError(
                    f"step {step}: {path} holds a string that is not valid UTF-8"
                ) from None
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ReleaseError(f"step {step}: {path} holds a non-finite number")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _check_json_value(item, f"{path}[{index}]", step)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ReleaseError(
                    f"step {step}: {path} holds a key that is not a string"
                )
            _check_json_value(item, f"{path}.{key}", step)
        return
    raise ReleaseError(
        f"step {step}: {path} holds a {_json_type_name(value)}; quote it so "
        "that it is a string"
    )


def _check_contract(definition: StepDefinition) -> None:
    """Refuse a contract that would not survive the record's JSON encoding.

    Args:
        definition: The step's definition.

    Raises:
        ReleaseError: If any part of the contract is not JSON.
    """
    _check_json_value(definition.config, "config", definition.name)
    for section, specs in (
        ("inputs", definition.inputs),
        ("outputs", definition.outputs),
    ):
        for name, spec in specs.items():
            _check_json_value(
                {
                    "type": spec.type,
                    "required": spec.required,
                    "description": spec.description,
                },
                f"{section}.{name}",
                definition.name,
            )


def _shared_path_covers(
    included: Path, root: Path, shared_files: tuple[str, ...]
) -> bool:
    """Return whether a ``shared_files`` entry covers an included file.

    A shared entry is a catalogue-relative path to a file or a directory
    (:mod:`gbcommon.catalogue.contenthash`), so a directory covers every
    file below it, except the paths the content hash excludes.

    Args:
        included: The resolved included file.
        root: The resolved catalogue root.
        shared_files: The definition's declared shared paths.

    Returns:
        ``True`` when the include is covered by the content hash.
    """
    relative = included.relative_to(root)
    if any(
        fnmatch.fnmatchcase(part, pattern)
        for part in relative.parts
        for pattern in DEFAULT_EXCLUDES
    ):
        return False
    for raw in shared_files:
        posix = PurePosixPath(raw)
        windows = PureWindowsPath(raw)
        if (
            posix.is_absolute()
            or windows.is_absolute()
            or windows.drive
            or windows.root
            or ".." in posix.parts
        ):
            continue
        shared = root.joinpath(*posix.parts).resolve()
        if included == shared or shared in included.parents:
            return True
    return False


def _check_template_includes(
    repo_root: Path,
    step_dir: str,
    definition: StepDefinition,
    implementations: list[Implementation],
) -> None:
    """Refuse a template include the release does not cover.

    An include inside the step directory is part of the step tree, so the
    content hash always covers it.  An include elsewhere is covered only by
    a ``shared_files`` entry; anything else would be read by the step yet
    travel in neither the content hash nor a packaged copy.

    Args:
        repo_root: The repository root directory.
        step_dir: The step directory, relative to ``repo_root``.
        definition: The step's definition.
        implementations: The implementations found for the step.

    Raises:
        ReleaseError: If a template includes an uncovered file; the message
            names the template and the included file.
    """
    root = Path(repo_root).resolve()
    step_path = (root / step_dir).resolve()
    for impl in implementations:
        if impl.template is None:
            continue
        for included in included_files(impl.template, root=root):
            if included == step_path or included.is_relative_to(step_path):
                continue
            if _shared_path_covers(included, root, definition.shared_files):
                continue
            relative = included.relative_to(root).as_posix()
            raise ReleaseError(
                f"step {definition.name}: template {impl.template} includes "
                f"{relative}, which is outside the step directory and not "
                "covered by the definition's shared_files; list it in "
                "shared_files"
            )


def _step_description(
    repo_root: Path,
    step_dir: str,
    definition: StepDefinition,
    images: tuple[str, ...],
) -> StepDescription:
    """Derive the step description from the working tree at ``step_dir``.

    Args:
        repo_root: The repository root directory.
        step_dir: The step directory, relative to ``repo_root``.
        definition: The step's definition, loaded from the same tree.
        images: The image references declared for the step; exactly one
            fills a template's ``${IMAGE_REF}`` placeholder.

    Returns:
        The description of the step's contract and implementations, sorted by
        implementation directory.

    Raises:
        ReleaseError: If a ``step.yaml`` cannot be used, a template
            implementation cannot be rendered, a template includes a file
            the release does not cover, or the contract or an
            implementation cannot be described.  The message names the
            offending file or value.
    """

    def broken_template(message: str) -> None:
        raise ReleaseError(f"cannot describe the step implementation: {message}")

    def unreadable(message: str) -> None:
        raise ReleaseError(f"cannot describe the step implementation: {message}")

    implementations = find_implementations(
        Path(repo_root) / step_dir,
        definition.ref,
        root=Path(repo_root),
        images=images,
        on_broken_template=broken_template,
        on_unreadable=unreadable,
    )
    _check_contract(definition)
    _check_template_includes(repo_root, step_dir, definition, implementations)
    described: list[ImplementationDescription] = []
    for impl in implementations:
        name = impl.dir.name
        if not _is_implementation_dir(name):
            raise ReleaseError(
                f"cannot describe implementation directory {name!r}: a release "
                "record holds a plain directory name"
            )
        path = impl.template if impl.template is not None else impl.dir / "step.yaml"
        described.append(
            ImplementationDescription(
                dir=name,
                environments=_implementation_environments(impl.data, path),
                requires_environment_variables=_required_environment_variables(
                    impl.data, path
                ),
            )
        )
    return StepDescription(
        contract=ContractDescription(
            config=definition.config,
            inputs=dict(definition.inputs),
            outputs=dict(definition.outputs),
        ),
        implementations=tuple(sorted(described, key=lambda impl: impl.dir)),
    )


def describe_step(
    repo_root: Path,
    step_dir: str,
    images: tuple[str, ...] = (),
) -> StepDescription:
    """Derive the step description from the tree at ``repo_root``.

    Args:
        repo_root: The repository root directory.
        step_dir: The step directory, relative to ``repo_root``.
        images: The image references declared for the step.

    Returns:
        The description of the step's contract and implementations.

    Raises:
        ReleaseError: If the definition cannot be loaded or the description
            cannot be derived.
    """
    definition = load_step_definition(repo_root, step_dir)
    return _step_description(repo_root, step_dir, definition, tuple(images))


def dropped_environments(old: StepDescription, new: StepDescription) -> list[str]:
    """Return the environments ``new`` no longer admits that ``old`` did.

    An implementation's empty subtype list means it admits every subtype of
    the class.  Environments are merged across implementations, so a class
    stays admitted while any implementation admits it.  Class names are
    compared case-insensitively, as step resolution compares them.

    Args:
        old: The previous release's description.
        new: The description being released.

    Returns:
        The dropped environments, named ``Class`` when the class is gone and
        ``Class/subtype`` when only that subtype is gone, sorted.
    """
    merged_old = _merged_environments(old)
    merged_new = _merged_environments(new)
    dropped: list[str] = []
    for key, (name, old_subtypes) in merged_old.items():
        if key not in merged_new:
            dropped.append(name)
            continue
        new_subtypes = merged_new[key][1]
        if new_subtypes is None:
            continue
        if old_subtypes is None:
            dropped.append(name)
        else:
            dropped.extend(
                f"{name}/{subtype}" for subtype in sorted(old_subtypes - new_subtypes)
            )
    return sorted(dropped)


def _merged_environments(
    description: StepDescription,
) -> dict[str, tuple[str, "set[str] | None"]]:
    """Merge a description's environments by class.

    Returns:
        Class key (lower case) to ``(class name, subtypes)``; ``None``
        subtypes means every subtype.
    """
    merged: dict[str, tuple[str, "set[str] | None"]] = {}
    for implementation in description.implementations:
        for name, subtypes in implementation.environments.items():
            key = name.lower()
            existing = merged.get(key)
            display = existing[0] if existing is not None else name
            if not subtypes:
                merged[key] = (display, None)
            elif existing is not None and existing[1] is None:
                merged[key] = (display, None)
            else:
                union = set(subtypes)
                if existing is not None and existing[1] is not None:
                    union |= existing[1]
                merged[key] = (display, union)
    return merged


def build_step_release_record(
    repo_root: Path,
    step_dir: str,
    commit: str,
    source: str,
    images: tuple[str, ...] = (),
) -> StepReleaseRecord:
    """Build the release record for the step at ``step_dir``.

    Args:
        repo_root: The repository root directory.
        step_dir: The step directory, relative to ``repo_root``.
        commit: The 40-character lowercase hex git commit being released.
        source: The git URI of the repo the release is cut from, stored
            canonical (:func:`~gbcommon.catalogue.source.canonical_source`).
        images: Image references by digest the step runs.

    Returns:
        The record, with the content hash of the step tree (shared files
        included) as it stands in the working tree, and the description
        derived from the same tree.

    Raises:
        ReleaseError: If ``commit``, ``source`` or an image reference is
            malformed, the step has no single definition, the definition
            carries no version, a template implementation cannot be rendered
            or includes an uncovered file, the description cannot be derived,
            or a content hash cannot be computed.
    """
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
        raise ReleaseError("commit must be 40 lowercase hex characters")
    if not isinstance(source, str) or not source:
        raise ReleaseError("source must be a non-empty git URI")
    for image in images:
        if not isinstance(image, str) or not _IMAGE_REFERENCE_RE.fullmatch(image):
            raise ReleaseError(
                "image reference must be <reference>@sha256:<64 lowercase hex "
                f"characters>: {image!r}"
            )
    try:
        canonical = canonical_source(source)
    except ValueError as exc:
        raise ReleaseError(f"source: {exc}") from exc
    definition = load_step_definition(repo_root, step_dir)
    if definition.version is None:
        raise ReleaseError(
            f"step {definition.ref} carries no version; a step release needs "
            "a version in its definition"
        )
    description = _step_description(repo_root, step_dir, definition, tuple(images))
    try:
        content_hash = step_content_hash(
            repo_root, step_dir, definition.shared_files, images
        )
    except ContentHashError as exc:
        raise ReleaseError(f"cannot hash step {definition.name}: {exc}") from exc
    record = StepReleaseRecord(
        step=definition.name,
        version=definition.version,
        source=canonical,
        commit=commit,
        dir=step_dir,
        content_hash=content_hash,
        images=tuple(images),
        description=description,
    )
    # The builder must never write a record its own parser refuses.
    StepReleaseRecord.from_json(record.to_canonical_json())
    return record


def sign_step_release(record: StepReleaseRecord, private_key_pem: bytes) -> str:
    """Sign a step release record's canonical JSON.

    Args:
        record: The record to sign.
        private_key_pem: The PEM encoded PKCS#8 ECDSA P-256 private key.

    Returns:
        The base64 encoded signature.

    Raises:
        SignatureError: If the key cannot be loaded or is not ECDSA P-256.
    """
    return sign_blob(record.to_canonical_json(), private_key_pem)


def _description_mismatch(
    recorded: StepDescription, actual: StepDescription
) -> str | None:
    """Return what differs between two descriptions of one step, or None.

    Args:
        recorded: The description the record carries.
        actual: The description derived from the tree.

    Returns:
        A plain-words statement of the first difference found, or None when
        the descriptions are equal.
    """
    recorded_dirs = [impl.dir for impl in recorded.implementations]
    actual_dirs = [impl.dir for impl in actual.implementations]
    duplicate = next(
        (
            directory
            for index, directory in enumerate(recorded_dirs)
            if directory in recorded_dirs[:index]
        ),
        None,
    )
    if duplicate is not None:
        return f"the record lists implementation {duplicate!r} more than once"
    recorded_impls = {impl.dir: impl for impl in recorded.implementations}
    actual_impls = {impl.dir: impl for impl in actual.implementations}
    missing = sorted(set(recorded_impls) - set(actual_impls))
    if missing:
        listed = ", ".join(repr(name) for name in missing)
        return f"the record lists an implementation the tree lacks: {listed}"
    extra = sorted(set(actual_impls) - set(recorded_impls))
    if extra:
        listed = ", ".join(repr(name) for name in extra)
        return f"the tree has an implementation the record does not list: {listed}"
    if recorded_dirs != actual_dirs:
        return (
            "the record lists the implementations in a different order than "
            f"the tree: the record says {recorded_dirs}, the tree says "
            f"{actual_dirs}"
        )
    for name in sorted(set(recorded_impls) & set(actual_impls)):
        recorded_impl = recorded_impls[name]
        actual_impl = actual_impls[name]
        if recorded_impl.environments != actual_impl.environments:
            return (
                f"implementation {name!r} declares different environments: "
                f"the record says {_fmt_environments(recorded_impl.environments)}, "
                f"the tree says {_fmt_environments(actual_impl.environments)}"
            )
        if (
            recorded_impl.requires_environment_variables
            != actual_impl.requires_environment_variables
        ):
            return (
                f"implementation {name!r} requires different environment "
                f"variables: the record says "
                f"{list(recorded_impl.requires_environment_variables)}, the "
                f"tree says {list(actual_impl.requires_environment_variables)}"
            )
    recorded_contract = _description_json(recorded)["contract"]
    actual_contract = _description_json(actual)["contract"]
    if _canonical(recorded_contract) != _canonical(actual_contract):
        return f"the contract differs: {_contract_changes(recorded, actual)}"
    return None


def _fmt_environments(environments: dict[str, tuple[str, ...]]) -> str:
    """Render an environments mapping for a mismatch message."""
    listed = ", ".join(
        f"{name}: [{', '.join(subtypes)}]"
        for name, subtypes in sorted(environments.items())
    )
    return f"{{{listed}}}"


def _canonical(value: Any) -> str:
    """Render a parsed JSON value for comparison, with sorted object keys."""
    return json.dumps(value, sort_keys=True)


def _contract_changes(recorded: StepDescription, actual: StepDescription) -> str:
    """Describe the contract difference between two descriptions.

    The two descriptions are rebuilt as definitions and run through
    :func:`gbcommon.catalogue.contractdiff.diff_definitions`, so the message
    is the same plain-words change list a release bump check reports.

    Args:
        recorded: The description the record carries.
        actual: The description derived from the tree.

    Returns:
        The joined change messages, or a generic statement when the diff
        reports no change for a difference in the raw schemas.
    """
    old = StepDefinition(
        name="step",
        major=1,
        description="",
        config=recorded.contract.config,
        inputs=recorded.contract.inputs,
        outputs=recorded.contract.outputs,
    )
    new = StepDefinition(
        name="step",
        major=1,
        description="",
        config=actual.contract.config,
        inputs=actual.contract.inputs,
        outputs=actual.contract.outputs,
    )
    changes = sorted(diff_definitions(old, new).changes, key=lambda change: change.path)
    listed = "; ".join(change.message for change in changes)
    return listed or "the config schema, inputs or outputs differ"


def refuse_excluded_names(
    repo_root: Path, step_dir: str, shared_files: "list[str] | tuple[str, ...]"
) -> None:
    """Refuse an excluded name inside the step directory or a shared path.

    The content hash skips :data:`~gbcommon.catalogue.contenthash.DEFAULT_EXCLUDES`
    names such as ``__pycache__`` and ``*.pyc``.  A tree that carries one
    cannot be fully described by its content hash, so verification refuses
    it instead of accepting code the hash does not cover.

    Args:
        repo_root: The repository root directory.
        step_dir: The step directory, relative to ``repo_root``.
        shared_files: The step's declared shared paths.

    Raises:
        ReleaseError: If a path inside the step directory or a shared path
            matches an exclude pattern.  The message names the path.
    """
    root = Path(repo_root)
    for raw in (step_dir, *shared_files):
        relative = PurePosixPath(raw)
        if has_excluded_name(raw):
            raise ReleaseError(
                f"step tree holds {relative.as_posix()!r}, a name the "
                "content hash skips"
            )
        path = root.joinpath(*relative.parts)
        if path.is_dir() and not path.is_symlink():
            _scan_for_excluded(path, relative)


def has_excluded_name(path: str) -> bool:
    """Return whether a part of the POSIX ``path`` is a name the hash skips."""
    return any(_is_excluded_name(part) for part in PurePosixPath(path).parts)


def _is_excluded_name(name: str) -> bool:
    """Return whether ``name`` matches a content-hash exclude pattern."""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in DEFAULT_EXCLUDES)


def _scan_for_excluded(directory: Path, relative: PurePosixPath) -> None:
    """Walk ``directory`` and refuse the first excluded child name."""
    try:
        children = sorted(os.scandir(directory), key=lambda entry: entry.name)
    except OSError as exc:
        raise ReleaseError(
            f"cannot read directory {relative.as_posix()!r}: {exc}"
        ) from exc
    for child in children:
        child_relative = relative / child.name
        if _is_excluded_name(child.name):
            raise ReleaseError(
                f"step tree holds {child_relative.as_posix()!r}, a name the "
                "content hash skips"
            )
        try:
            is_dir = child.is_dir(follow_symlinks=False)
        except OSError as exc:
            raise ReleaseError(
                f"cannot inspect path {child_relative.as_posix()!r}: {exc}"
            ) from exc
        if is_dir:
            _scan_for_excluded(Path(child.path), child_relative)


def verify_step_tree(repo_root: Path, record: StepReleaseRecord) -> None:
    """Verify that the working tree matches a step release record.

    Recomputes the content hash of the step tree at ``record.dir`` and
    compares it with the record, and derives the step description from the
    same tree and compares it with the record's.

    Args:
        repo_root: The repository root directory.
        record: The step release record to verify against.

    Raises:
        ReleaseError: If the tree holds no single definition for the step,
            the definition names another step or version, the step
            description differs, or a content hash differs.
    """
    definition = load_step_definition(repo_root, record.dir)
    if definition.name != record.step:
        raise ReleaseError(
            f"the tree's definition names step {definition.name!r}, the "
            f"record says {record.step!r}"
        )
    if definition.version != record.version:
        raise ReleaseError(
            f"step {record.step}: the tree's definition names version "
            f"{definition.version!r}, the record says {record.version!r}"
        )
    refuse_excluded_names(repo_root, record.dir, definition.shared_files)
    actual_description = _step_description(
        repo_root, record.dir, definition, record.images
    )
    mismatch = _description_mismatch(record.description, actual_description)
    if mismatch is not None:
        raise ReleaseError(
            f"step description mismatch for step {record.step}: {mismatch}"
        )
    try:
        actual = step_content_hash(
            repo_root, record.dir, definition.shared_files, record.images
        )
    except ContentHashError as exc:
        raise ReleaseError(f"step {record.step}: {exc}") from exc
    if actual != record.content_hash:
        raise ReleaseError(
            f"content hash mismatch for step {record.step}: record has "
            f"{record.content_hash}, tree has {actual}"
        )


def verify_step_release(
    record_json: bytes,
    signature_b64: str,
    public_key_pem: bytes,
    repo_root: Path,
) -> StepReleaseRecord:
    """Verify a signed step release record against a tree.

    Checks the signature first, so unauthenticated input never reaches the
    JSON parser, then that the signed bytes are the record's canonical form
    (a valid signature always implies exactly one byte encoding of the
    record), then the tree's content against the record's content hash.

    Args:
        record_json: The canonical JSON bytes that were signed.
        signature_b64: The base64 encoded signature over ``record_json``.
        public_key_pem: The PEM encoded SubjectPublicKeyInfo public key.
        repo_root: The repository root directory to verify the tree against.

    Returns:
        The verified record.

    Raises:
        SignatureError: If the signature does not verify under the key.
        ReleaseError: If the signature verifies but the record is malformed,
            not in its canonical byte form, or the tree does not match it.
    """
    verify_blob(record_json, signature_b64, public_key_pem)
    record = StepReleaseRecord.from_json(record_json)
    if bytes(record_json) != record.to_canonical_json():
        raise ReleaseError(
            "the step release record is not in its canonical form; a valid "
            "signature must be over the record's canonical JSON"
        )
    verify_step_tree(repo_root, record)
    return record


def definition_from_yaml(text: str, source: str) -> StepDefinition:
    """Parse a definition from YAML text read out of git.

    Args:
        text: The definition.yaml contents.
        source: The place the text came from, for error messages.

    Returns:
        The parsed definition.

    Raises:
        ReleaseError: If the text is not valid YAML or does not follow the
            definition format.
    """
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ReleaseError(f"{source}: invalid YAML: {exc}") from exc
    try:
        return parse_definition(data, source=source)
    except DefinitionError as exc:
        raise ReleaseError(f"{source}: {exc}") from exc
