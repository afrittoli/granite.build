#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A catalogue step's ``config:`` values, validated and exported to its env.

The values a build may set for a step resolved from a catalogue are the
top-level keys of the step's merged ``config:`` that are not framework or
environment sections (:data:`gbserver.types.stepconfig.RESERVED_CONFIG_KEYS`).
Under ``catalogue_config_coercion: literal`` a string that is exactly a
literal of the field's declared type is converted to it first
(:func:`coerce_config_literals`). They are validated against the step's
``definition.yaml`` schema, which also supplies defaults, then exported to
the launched step as ``GB_CONFIG_<NAME>`` environment variables.
"""

import hashlib
import json
import math
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

from gbcommon.catalogue.definition import StepDefinition, load_definition
from gbserver.types.stepconfig import RESERVED_CONFIG_KEYS

#: The prefix every exported config variable carries.
CONFIG_ENV_PREFIX = "GB_CONFIG_"

_ENV_NAME_INVALID_RE = re.compile(r"[^A-Z0-9]")

#: An integer literal (``20``, ``-3``); anything else stays a string.
_INTEGER_LITERAL_RE = re.compile(r"[+-]?[0-9]+\Z")
#: A number literal (``0.7``, ``20``, ``-3.``); no exponent, so ``1e3``
#: stays a string and fails the schema like any other non-literal.
_NUMBER_LITERAL_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)\Z")


def extract_config_values(merged_config: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Return the catalogue-config values of a merged step ``config:``.

    Drops the reserved framework/environment sections and deep-copies the
    rest, so applying schema defaults cannot mutate the merged config.

    Args:
        merged_config: The step's merged ``config:`` mapping (or None).

    Returns:
        The definition-owned values, possibly empty.
    """
    if not isinstance(merged_config, Mapping):
        return {}
    return {
        key: deepcopy(value)
        for key, value in merged_config.items()
        if key not in RESERVED_CONFIG_KEYS
    }


#: Longer strings are not converted (int() refuses very long digit strings).
_MAX_LITERAL_LEN = 64


def _coerce_literal(declared: Any, value: str) -> Any:
    """The literal ``value`` converted to a type ``declared`` names, or itself.

    A string that is exactly a literal of the declared type becomes that
    value: an integer or number literal becomes a number, ``true`` and
    ``false`` become booleans.  Any other string (``"20 items"``, ``"1e3"``,
    ``""``) is returned unchanged, so it fails the schema check like any
    other non-literal.
    """
    types = declared if isinstance(declared, list) else [declared]
    if len(value) > _MAX_LITERAL_LEN:
        return value  # left for the schema check to refuse

    if "boolean" in types and value in ("true", "false"):
        return value == "true"
    if "integer" in types and _INTEGER_LITERAL_RE.fullmatch(value):
        return int(value)
    if "number" in types and _NUMBER_LITERAL_RE.fullmatch(value):
        number = float(value) if "." in value else int(value)
        if isinstance(number, float) and not math.isfinite(number):
            return value
        return number
    return value


def _coerce_config_literals(schema: Any, instance: Any) -> None:
    """Convert the string literals ``schema``'s properties declare, in place.

    Walks ``schema``'s ``properties`` alongside ``instance`` (a mapping),
    like :func:`gbcommon.catalogue.definition._apply_defaults`, and recurses
    into nested mappings.  Only mappings are touched; arrays and scalars are
    left as they are.
    """
    if not isinstance(schema, dict) or not isinstance(instance, dict):
        return
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    for name, subschema in properties.items():
        if name not in instance:
            continue
        value = instance[name]
        if isinstance(subschema, dict) and isinstance(value, str):
            value = _coerce_literal(subschema.get("type"), value)
        instance[name] = value
        _coerce_config_literals(subschema, value)


def coerce_config_literals(schema: Any, values: Dict[str, Any]) -> None:
    """Convert string literals to the type a config field's schema declares.

    A migration aid for builds whose typed placeholders were quoted
    (``limit: "$${LIMIT}"`` renders to the string ``"20"``): under
    ``catalogue_config_coercion: literal`` (the default), a string is
    converted when the field's declared type is integer, number or boolean
    and the string is exactly a literal of that type, before the config is
    checked against the schema.  Under ``off`` nothing is converted and the
    string fails the check.  The converted values are what the step is
    launched with and what lineage records.

    Args:
        schema: The definition's config schema.
        values: The extracted config values, converted in place.
    """
    from gbserver.catalogue.settings import catalogue_settings

    if catalogue_settings().catalogue_config_coercion != "literal":
        return
    _coerce_config_literals(schema, values)


def config_env_name(name: str) -> str:
    """Map a config property name to its ``GB_CONFIG_`` suffix.

    The name is upper-cased and every character outside ``[A-Z0-9]`` becomes
    ``_`` (``limit`` -> ``LIMIT``, ``foo-bar`` -> ``FOO_BAR``).

    Args:
        name: The property name.

    Returns:
        The suffix, without the ``GB_CONFIG_`` prefix.
    """
    return _ENV_NAME_INVALID_RE.sub("_", name.upper())


def config_env_value(value: Any) -> str:
    """Encode one validated config value for the environment.

    Strings pass through unchanged, booleans become ``true``/``false``, and
    everything else (integers, numbers, objects, arrays, null) is compact,
    key-sorted JSON.

    Args:
        value: The validated value.

    Returns:
        The string to export.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def config_env(values: Mapping[str, Any]) -> Dict[str, str]:
    """Encode validated config values as ``GB_CONFIG_<NAME>`` env entries.

    Args:
        values: The validated config (defaults included).

    Returns:
        The env entries. Callers must have checked
        :func:`config_env_collisions` first; a collision would silently keep
        the last value here.
    """
    return {
        CONFIG_ENV_PREFIX + config_env_name(name): config_env_value(value)
        for name, value in values.items()
    }


def config_env_collisions(values: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """Find property names that map to the same ``GB_CONFIG_`` variable.

    Args:
        values: The validated config (defaults included).

    Returns:
        ``(env_suffix, first_property, second_property)`` tuples, one per
        colliding pair after the first; empty when every name is distinct.
    """
    seen: Dict[str, str] = {}
    collisions: list[tuple[str, str, str]] = []
    for name in values:
        suffix = config_env_name(name)
        if suffix in seen:
            collisions.append((suffix, seen[suffix], name))
        else:
            seen[suffix] = name
    return collisions


def config_sha256(values: Mapping[str, Any]) -> str:
    """Return the sha256 of a validated config's canonical JSON.

    The canonical form is compact and key-sorted, matching the release
    record's encoding.

    Args:
        values: The validated config (defaults included).

    Returns:
        The lowercase hex digest.
    """
    canonical = json.dumps(
        dict(values), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def load_definition_for_step(
    step_dir: Path, name: str, major: int
) -> Optional[StepDefinition]:
    """Load the ``definition.yaml`` of the step in ``step_dir``.

    A step directory holds either ``definition.yaml`` or, for a multi-major
    step, ``definitions/*.yaml``; the latter is searched for the definition
    matching ``name``/``major``.

    Args:
        step_dir: The catalogue step directory (the parent of the
            implementation directory that holds ``step.yaml``).
        name: The step name from lineage.
        major: The step major from lineage.

    Returns:
        The parsed definition, or None when no matching definition exists.
    """
    direct = step_dir / "definition.yaml"
    if direct.is_file():
        defn = load_definition(direct)
        if defn.name == name and defn.major == major:
            return defn
    definitions_dir = step_dir / "definitions"
    if definitions_dir.is_dir():
        for path in sorted(definitions_dir.glob("*.yaml")):
            defn = load_definition(path)
            if defn.name == name and defn.major == major:
                return defn
    return None
