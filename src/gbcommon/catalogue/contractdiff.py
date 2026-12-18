#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Diff two step definitions and classify the contract change.

CI compares the definition.yaml in a PR with the one in the last release
(:func:`diff_definitions`) and classifies the change as additive, breaking
or a behaviour change; :func:`format_diff` renders the result as markdown
for a PR comment. Only definitions of the same step and major are compared:
a breaking change is released as a new major.
"""

import json
import sys
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

from gbcommon.catalogue.definition import (
    DefinitionError,
    IOSpec,
    StepDefinition,
    load_definition,
)


class Severity(IntEnum):
    """The severity of a contract change; higher is worse for step users."""

    NONE = 0
    ADDITIVE = 1
    BEHAVIOUR = 2
    BREAKING = 3


@dataclass(frozen=True)
class Change:
    """One contract change between two definitions.

    Attributes:
        severity: How the change affects step users.
        path: The dotted path of what changed, e.g. ``config.limit``.
        message: A short, plain-English description of the change.
    """

    severity: Severity
    path: str
    message: str


@dataclass(frozen=True)
class ContractDiff:
    """The set of changes between two step definitions.

    Attributes:
        changes: The individual changes, in unspecified order.
    """

    changes: tuple[Change, ...]

    @property
    def severity(self) -> Severity:
        """The overall severity: the maximum over the changes."""
        return max((change.severity for change in self.changes), default=Severity.NONE)


# Numeric bounds: a lower minimum (or higher maximum) accepts more values.
_LOWER_IS_LOOSER = ("minimum", "exclusiveMinimum", "minLength", "minItems")
_HIGHER_IS_LOOSER = ("maximum", "exclusiveMaximum", "maxLength", "maxItems")

# The schema keywords the diff analyses (or deliberately ignores): type,
# numeric bounds, enum, default, description, title, examples, and the
# object keywords properties and required. ``additionalProperties`` counts
# as handled only when it is boolean or absent on both sides. Any other
# keyword that changes is reported as breaking by ``_diff_unhandled``.
_HANDLED_KEYWORDS = frozenset(
    {
        "type",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "enum",
        "default",
        "description",
        "properties",
        "required",
        "title",
        "examples",
    }
)


def _fmt_value(value: object) -> str:
    """Format a schema value (default, bound) for a change message."""
    return json.dumps(value)


def _canonical(value: object) -> str:
    """Render a schema value for typed comparison.

    ``json.dumps`` distinguishes values Python equality conflates (1,
    ``True`` and 1.0), and ``sort_keys`` makes mappings order-insensitive.
    Values JSON cannot represent (e.g. YAML dates) fall back to ``repr``.
    """
    try:
        return json.dumps(value, sort_keys=True)
    except (TypeError, ValueError):
        return repr(value)


def _same_value(old: object, new: object) -> bool:
    """Compare two schema values so that 1, ``True`` and 1.0 all differ."""
    return _canonical(old) == _canonical(new)


def _fmt_type(type_: object) -> str:
    """Format a schema type for a change message."""
    if type_ is None:
        return "any"
    if isinstance(type_, list):
        if len(type_) == 1:
            return str(type_[0])
        head = ", ".join(str(part) for part in type_[:-1])
        return f"{head} or {type_[-1]}"
    return str(type_)


def _fmt_values(values: list[object]) -> str:
    """Format enum values for a change message."""
    return ", ".join(f"`{value}`" for value in values)


def _short(path: str) -> str:
    """Strip the ``config.`` prefix from a config field path, for messages."""
    return path[len("config.") :] if path.startswith("config.") else path


def _classify_type_change(  # pylint: disable=too-many-return-statements
    old: object, new: object
) -> str | None:
    """Classify a schema type change.

    Args:
        old: The old ``type`` value (a string, a list of strings, or absent).
        new: The new ``type`` value.

    Returns:
        ``"wider"``, ``"narrower"``, ``"other"``, or None when unchanged.
    """
    if new is None:
        return "wider"
    if old is None:
        return "narrower"
    old_types = set(old) if isinstance(old, list) else {old}
    new_types = set(new) if isinstance(new, list) else {new}
    if old_types == new_types:
        return None
    if old_types == {"integer"} and new_types == {"number"}:
        return "wider"
    if old_types == {"number"} and new_types == {"integer"}:
        return "narrower"
    if old_types < new_types:
        return "wider"
    if new_types < old_types:
        return "narrower"
    return "other"


def _diff_type(
    old: dict, new: dict, path: str, field: str, changes: list[Change]
) -> None:
    """Diff the ``type`` of one property schema."""
    old_type, new_type = old.get("type"), new.get("type")
    if old_type == new_type:
        return
    kind = _classify_type_change(old_type, new_type)
    if kind is None:
        return
    old_fmt, new_fmt = _fmt_type(old_type), _fmt_type(new_type)
    if kind == "wider":
        changes.append(
            Change(
                Severity.ADDITIVE,
                path,
                f"widens type of `{field}` from {old_fmt} to {new_fmt}",
            )
        )
    elif kind == "narrower":
        changes.append(
            Change(
                Severity.BREAKING,
                path,
                f"narrows type of `{field}` from {old_fmt} to {new_fmt}",
            )
        )
    else:
        changes.append(
            Change(
                Severity.BREAKING,
                path,
                f"changes type of `{field}` from {old_fmt} to {new_fmt}",
            )
        )


def _diff_bounds(
    old: dict, new: dict, path: str, field: str, changes: list[Change]
) -> None:
    """Diff the numeric bounds (minimum, maxLength, ...) of one property schema."""
    for key in (*_LOWER_IS_LOOSER, *_HIGHER_IS_LOOSER):
        old_value, new_value = old.get(key), new.get(key)
        if old_value == new_value:
            continue
        numeric = all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in (old_value, new_value)
            if value is not None
        )
        if old_value is None:
            changes.append(
                Change(
                    Severity.BREAKING,
                    path,
                    f"adds {key} of `{field}` ({_fmt_value(new_value)})",
                )
            )
        elif new_value is None:
            changes.append(
                Change(Severity.ADDITIVE, path, f"removes {key} of `{field}`")
            )
        elif not numeric:
            changes.append(
                Change(
                    Severity.BREAKING,
                    path,
                    f"changes {key} of `{field}` from {_fmt_value(old_value)}"
                    f" to {_fmt_value(new_value)}",
                )
            )
        else:
            if key in _LOWER_IS_LOOSER:
                looser = new_value < old_value
            else:
                looser = new_value > old_value
            if looser:
                verb, severity = "relaxes", Severity.ADDITIVE
            else:
                verb, severity = "tightens", Severity.BREAKING
            changes.append(
                Change(
                    severity,
                    path,
                    f"{verb} {key} of `{field}` from {_fmt_value(old_value)}"
                    f" to {_fmt_value(new_value)}",
                )
            )


def _diff_enum(
    old: dict, new: dict, path: str, field: str, changes: list[Change]
) -> None:
    """Diff the ``enum`` of one property schema."""
    old_enum, new_enum = old.get("enum"), new.get("enum")
    if old_enum == new_enum:
        return
    if old_enum is None:
        changes.append(Change(Severity.BREAKING, path, f"adds enum to `{field}`"))
        return
    if new_enum is None:
        changes.append(Change(Severity.ADDITIVE, path, f"removes enum from `{field}`"))
        return
    added = [value for value in new_enum if value not in old_enum]
    removed = [value for value in old_enum if value not in new_enum]
    if added:
        plural = "s" if len(added) > 1 else ""
        changes.append(
            Change(
                Severity.ADDITIVE,
                path,
                f"adds enum value{plural} {_fmt_values(added)} to `{field}`",
            )
        )
    if removed:
        plural = "s" if len(removed) > 1 else ""
        changes.append(
            Change(
                Severity.BREAKING,
                path,
                f"removes enum value{plural} {_fmt_values(removed)} from `{field}`",
            )
        )


def _diff_default(
    old: dict, new: dict, path: str, field: str, changes: list[Change]
) -> None:
    """Diff the ``default`` of one property schema."""
    had_default, has_default = "default" in old, "default" in new
    if had_default and has_default:
        if not _same_value(old["default"], new["default"]):
            changes.append(
                Change(
                    Severity.BEHAVIOUR,
                    path,
                    f"changes default of `{field}` from {_fmt_value(old['default'])}"
                    f" to {_fmt_value(new['default'])}",
                )
            )
    elif has_default:
        changes.append(
            Change(
                Severity.ADDITIVE,
                path,
                f"adds default {_fmt_value(new['default'])} to `{field}`",
            )
        )
    elif had_default:
        changes.append(
            Change(Severity.BEHAVIOUR, path, f"removes default of `{field}`")
        )


def _diff_field(
    old: dict,
    new: dict,
    path: str,
    was_required: bool,
    is_required: bool,
    changes: list[Change],
) -> None:
    """Diff two schemas of the same config field.

    Args:
        old: The old property schema.
        new: The new property schema.
        path: The dotted change path of the field (e.g. ``config.limit``).
        was_required: Whether the parent object listed the field as required.
        is_required: Whether the new parent object lists it as required.
        changes: The change list to append to.
    """
    field = _short(path)
    if was_required and not is_required:
        changes.append(
            Change(Severity.ADDITIVE, path, f"field `{field}` is no longer required")
        )
    elif not was_required and is_required:
        changes.append(
            Change(Severity.BREAKING, path, f"field `{field}` is now required")
        )
    _diff_type(old, new, path, field, changes)
    _diff_bounds(old, new, path, field, changes)
    _diff_enum(old, new, path, field, changes)
    _diff_default(old, new, path, field, changes)
    if old.get("description") != new.get("description"):
        changes.append(
            Change(Severity.ADDITIVE, path, f"changes description of `{field}`")
        )


def _added_field(
    prop: dict, path: str, is_required: bool, changes: list[Change]
) -> None:
    """Record the addition of a config field."""
    field = _short(path)
    details = []
    if prop.get("type") is not None:
        details.append(_fmt_type(prop["type"]))
    if "default" in prop:
        details.append(f"default {_fmt_value(prop['default'])}")
    else:
        details.append("no default")
    detail = f" ({', '.join(details)})"
    if is_required and "default" not in prop:
        changes.append(
            Change(
                Severity.BREAKING,
                path,
                f"adds required config field `{field}`{detail}",
            )
        )
    else:
        kind = "required" if is_required else "optional"
        changes.append(
            Change(
                Severity.ADDITIVE,
                path,
                f"adds {kind} config field `{field}`{detail}",
            )
        )


def _diff_unhandled(old: dict, new: dict, path: str, changes: list[Change]) -> None:
    """Flag every keyword change the diff does not analyse as breaking.

    The diff only reasons about :data:`_HANDLED_KEYWORDS`; a change to any
    other keyword (``items``, ``pattern``, ``$ref``, schema-valued
    ``additionalProperties``, ...) is unanalysed, so it is conservatively
    reported as breaking rather than silently ignored.

    Args:
        old: The old (sub-)schema.
        new: The new (sub-)schema.
        path: The dotted change path of the schema (e.g. ``config``).
        changes: The change list to append to.
    """
    skip = set(_HANDLED_KEYWORDS)
    old_additional, new_additional = old.get("additionalProperties"), new.get(
        "additionalProperties"
    )
    if all(
        value is None or isinstance(value, bool)
        for value in (old_additional, new_additional)
    ):
        skip.add("additionalProperties")
    field = _short(path)
    for key in sorted(set(old) | set(new)):
        if key in skip:
            continue
        if not _same_value(old.get(key), new.get(key)):
            changes.append(
                Change(
                    Severity.BREAKING,
                    path,
                    f"changes `{key}` of `{field}` (not analysed; treated as breaking)",
                )
            )


def _diff_object(old: dict, new: dict, path: str, changes: list[Change]) -> None:
    """Diff two object schemas, walking their properties recursively.

    Args:
        old: The old object schema.
        new: The new object schema.
        path: The dotted change path of the object (e.g. ``config``).
        changes: The change list to append to.
    """
    old_additional = old.get("additionalProperties")
    new_additional = new.get("additionalProperties")
    if old_additional is False and new_additional is not False:
        changes.append(
            Change(
                Severity.ADDITIVE,
                path,
                f"allows additional properties in `{_short(path)}`",
            )
        )
    elif old_additional is not False and new_additional is False:
        changes.append(
            Change(
                Severity.BREAKING,
                path,
                f"disallows additional properties in `{_short(path)}`",
            )
        )
    old_properties = old.get("properties") or {}
    new_properties = new.get("properties") or {}
    old_required = set(old.get("required") or [])
    new_required = set(new.get("required") or [])
    for name in sorted(old_properties):
        if name not in new_properties:
            changes.append(
                Change(
                    Severity.BREAKING,
                    f"{path}.{name}",
                    f"removes config field `{_short(f'{path}.{name}')}`",
                )
            )
    for name in sorted(new_properties):
        if name in old_properties:
            _diff_field(
                old_properties[name],
                new_properties[name],
                f"{path}.{name}",
                name in old_required,
                name in new_required,
                changes,
            )
        else:
            _added_field(
                new_properties[name], f"{path}.{name}", name in new_required, changes
            )
    for name in sorted(set(old_properties) & set(new_properties)):
        _diff_object(
            old_properties[name], new_properties[name], f"{path}.{name}", changes
        )
    _diff_unhandled(old, new, path, changes)


def _diff_step(old: StepDefinition, new: StepDefinition, changes: list[Change]) -> None:
    """Diff the step-level fields (deprecation, replaced_by, description)."""
    if old.deprecated != new.deprecated:
        if new.deprecated:
            note = f" (replaced by `{new.replaced_by}`)" if new.replaced_by else ""
            changes.append(
                Change(
                    Severity.BEHAVIOUR,
                    "deprecated",
                    f"marks the step deprecated{note}",
                )
            )
        else:
            changes.append(
                Change(Severity.ADDITIVE, "deprecated", "removes the deprecation")
            )
    elif new.deprecated and old.replaced_by != new.replaced_by:
        changes.append(
            Change(
                Severity.BEHAVIOUR,
                "replaced_by",
                f"changes replaced_by from `{old.replaced_by}` to `{new.replaced_by}`",
            )
        )
    if old.description != new.description:
        changes.append(
            Change(Severity.ADDITIVE, "description", "changes the step description")
        )


def _diff_io(
    section: str,
    old: dict[str, IOSpec],
    new: dict[str, IOSpec],
    changes: list[Change],
) -> None:
    """Diff the ``inputs`` or ``outputs`` mappings of two definitions.

    Args:
        section: ``"inputs"`` or ``"outputs"``.
        old: The old name-to-spec mapping.
        new: The new name-to-spec mapping.
        changes: The change list to append to.
    """
    singular = section[:-1]
    for name in sorted(old):
        if name not in new:
            changes.append(
                Change(
                    Severity.BREAKING,
                    f"{section}.{name}",
                    f"removes {singular} `{name}`",
                )
            )
    for name in sorted(new):
        old_spec, new_spec = old.get(name), new[name]
        if old_spec is None:
            if section == "inputs" and new_spec.required:
                changes.append(
                    Change(
                        Severity.BREAKING,
                        f"{section}.{name}",
                        f"adds required {singular} `{name}` ({new_spec.type})",
                    )
                )
            elif section == "inputs":
                changes.append(
                    Change(
                        Severity.ADDITIVE,
                        f"{section}.{name}",
                        f"adds optional {singular} `{name}` ({new_spec.type})",
                    )
                )
            else:
                changes.append(
                    Change(
                        Severity.ADDITIVE,
                        f"{section}.{name}",
                        f"adds {singular} `{name}` ({new_spec.type})",
                    )
                )
            continue
        if old_spec.type != new_spec.type:
            changes.append(
                Change(
                    Severity.BREAKING,
                    f"{section}.{name}",
                    f"changes type of {singular} `{name}`"
                    f" from {old_spec.type} to {new_spec.type}",
                )
            )
        if section == "inputs" and old_spec.required != new_spec.required:
            if new_spec.required:
                changes.append(
                    Change(
                        Severity.BREAKING,
                        f"{section}.{name}",
                        f"input `{name}` is now required",
                    )
                )
            else:
                changes.append(
                    Change(
                        Severity.ADDITIVE,
                        f"{section}.{name}",
                        f"input `{name}` is no longer required",
                    )
                )
        if old_spec.description != new_spec.description:
            changes.append(
                Change(
                    Severity.ADDITIVE,
                    f"{section}.{name}",
                    f"changes description of {singular} `{name}`",
                )
            )


def diff_definitions(
    old: StepDefinition | None,
    new: StepDefinition,
    old_content_hash: str | None = None,
    new_content_hash: str | None = None,
) -> ContractDiff:
    """Diff two definitions of the same step and major.

    Args:
        old: The released definition; None when the step is new.
        new: The definition proposed in the PR.
        old_content_hash: The released implementation's content hash, if known.
        new_content_hash: The proposed implementation's content hash, if known.

    Returns:
        The classified changes between the two definitions.

    Raises:
        ValueError: If the definitions differ in name or major; only the
            same major is compared.
    """
    if old is None:
        return ContractDiff((Change(Severity.ADDITIVE, "", f"new step `{new.ref}`"),))
    if old.name != new.name:
        raise ValueError(
            f"cannot compare steps with different names: {old.name!r} and {new.name!r}"
        )
    if old.major != new.major:
        raise ValueError(
            f"cannot compare steps with different majors: {old.major} and {new.major}"
        )
    changes: list[Change] = []
    _diff_step(old, new, changes)
    _diff_object(old.config, new.config, "config", changes)
    _diff_io("inputs", old.inputs, new.inputs, changes)
    _diff_io("outputs", old.outputs, new.outputs, changes)
    if (
        not changes
        and old_content_hash is not None
        and new_content_hash is not None
        and old_content_hash != new_content_hash
    ):
        changes.append(
            Change(
                Severity.BEHAVIOUR,
                "content",
                "implementation changed; contract unchanged",
            )
        )
    return ContractDiff(tuple(changes))


def format_diff(diff: ContractDiff, ref: str) -> str:
    """Render a contract diff as markdown for a PR comment.

    Args:
        diff: The diff to render.
        ref: The step reference the diff is about (e.g. ``eval/unitxt@1``).

    Returns:
        A heading line with the overall severity, then one bullet per
        change sorted by severity (highest first) then path.
    """
    lines = [f"**{ref}: {diff.severity.name.lower()}**", ""]
    if not diff.changes:
        lines.append("No contract change.")
    else:
        ordered = sorted(
            diff.changes, key=lambda change: (-change.severity.value, change.path)
        )
        lines.extend(f"- {change.message}" for change in ordered)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Run the contract diff CLI.

    Args:
        argv: The command line arguments; defaults to ``sys.argv[1:]``.

    Returns:
        1 when the change is breaking, 0 otherwise, 2 on a usage or load
        error.
    """
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) != 2:
        print(
            "usage: python -m gbcommon.catalogue.contractdiff OLD NEW",
            file=sys.stderr,
        )
        return 2
    try:
        old = load_definition(Path(args[0]))
        new = load_definition(Path(args[1]))
    except (OSError, DefinitionError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    try:
        diff = diff_definitions(old, new)
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    print(format_diff(diff, new.ref))
    return 1 if diff.severity is Severity.BREAKING else 0


if __name__ == "__main__":
    sys.exit(main())
