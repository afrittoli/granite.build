# SPDX-License-Identifier: Apache-2.0

"""Per-build catalogue namespace mappings: ``gb build start --catalogue ns=target``.

A mapping says which of the space's catalogues a reference's namespace
resolves from, for one build: the target is a local key or a source URI
naming exactly one catalogue whose record names the namespace.  The CLI
writes the mappings into the build archive as
:data:`CATALOGUE_MAPPINGS_FILE`; the archive is stored with the build, so a
restart of the build uses the same mappings.  Unlike step overrides,
mappings are accepted by production servers: they only choose among the
space's verified catalogues, never add one.
"""

import re
from typing import Any, Dict, Sequence, Tuple

import yaml

#: The file in the build archive that holds the build's namespace mappings.
CATALOGUE_MAPPINGS_FILE = "gb-catalogue-mappings.yaml"

#: The catalogue name reserved for a catalogue published by the Granite.build
#: project; no space entry, alias, mapping or release record may use it.
RESERVED_CATALOGUE_NAME = "gb"

#: Prefix of every CLI error about a ``--catalogue`` value, so the message
#: names the flag (with its metavar) the user got wrong.
CATALOGUE_FLAG_ERROR_PREFIX = "--catalogue NS=TARGET: "

_NAMESPACE_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


class CatalogueMappingError(ValueError):
    """A ``--catalogue`` value or the mappings file is malformed."""


def _is_uri(value: str) -> bool:
    """Whether a mapping target is a source URI rather than a local key."""
    return "://" in value and not any(
        c.isspace() or c == "\\" or ord(c) < 0x20 for c in value
    )


def is_valid_namespace(namespace: str) -> bool:
    """Whether ``namespace`` is a namespace a mapping may be saved for."""
    return bool(_NAMESPACE_RE.fullmatch(namespace))


def is_valid_target(target: str) -> bool:
    """Whether ``target`` is a local key or a source URI a mapping may name."""
    return bool(_KEY_RE.fullmatch(target)) or _is_uri(target)


def parse_catalogue_flag(value: str) -> Tuple[str, str]:
    """Parse one ``--catalogue <namespace>=<key-or-source-uri>`` value.

    Raises:
        CatalogueMappingError: If it is malformed.
    """
    namespace, sep, target = value.partition("=")
    namespace, target = namespace.strip(), target.strip()
    if not sep or not namespace or not target:
        raise CatalogueMappingError(
            f"--catalogue must be <namespace>=<key-or-source-uri>, got {value!r}"
        )
    if not is_valid_namespace(namespace):
        raise CatalogueMappingError(
            f"invalid catalogue namespace {namespace!r}: [a-z0-9][a-z0-9-]*"
        )
    if namespace == RESERVED_CATALOGUE_NAME:
        raise CatalogueMappingError(
            f"the namespace {RESERVED_CATALOGUE_NAME!r} is reserved for the "
            "Granite.build project and cannot be mapped"
        )
    if not is_valid_target(target):
        raise CatalogueMappingError(
            f"invalid mapping target {target!r}: a local key or a source uri"
        )
    return namespace, target


def parse_catalogue_flags(values: Sequence[str]) -> Dict[str, str]:
    """Parse every ``--catalogue`` value of one command invocation.

    Raises:
        CatalogueMappingError: If a value is malformed or maps one namespace
            twice.
    """
    mappings: Dict[str, str] = {}
    for value in values or ():
        try:
            namespace, target = parse_catalogue_flag(value)
        except CatalogueMappingError as exc:
            raise CatalogueMappingError(
                f"{CATALOGUE_FLAG_ERROR_PREFIX}{exc}"
            ) from exc
        if namespace in mappings:
            raise CatalogueMappingError(
                f"{CATALOGUE_FLAG_ERROR_PREFIX}namespace {namespace} is mapped twice"
            )
        mappings[namespace] = target
    return mappings


def dump_catalogue_mappings(
    mappings: Dict[str, str], by_commit: bool = False
) -> str:
    """The text of :data:`CATALOGUE_MAPPINGS_FILE` for ``mappings``.

    ``by_commit`` records that the mappings were given with
    ``--disambiguate-by-commit``: recipe-pinned steps may then pick the
    candidate whose record phase matches the recipe's commit.
    """
    return yaml.safe_dump(
        {"mappings": dict(mappings or {}), "by_commit": bool(by_commit)},
        sort_keys=False,
    )


def load_catalogue_mappings(text: str) -> Tuple[Dict[str, str], bool]:
    """Read :data:`CATALOGUE_MAPPINGS_FILE`; return ``(mappings, by_commit)``.

    Raises:
        CatalogueMappingError: If the file is malformed.
    """
    try:
        data: Any = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise CatalogueMappingError(
            f"{CATALOGUE_MAPPINGS_FILE}: invalid YAML: {exc}"
        ) from exc
    if data is None:
        data = {}
    if not isinstance(data, dict) or set(data) - {"mappings", "by_commit"}:
        raise CatalogueMappingError(
            f"{CATALOGUE_MAPPINGS_FILE}: expected a mapping with only "
            "'mappings' and 'by_commit' keys"
        )
    raw = data.get("mappings") or {}
    if not isinstance(raw, dict):
        raise CatalogueMappingError(
            f"{CATALOGUE_MAPPINGS_FILE}: 'mappings' must map namespaces to "
            "keys or source uris"
        )
    by_commit = data.get("by_commit") or False
    if not isinstance(by_commit, bool):
        raise CatalogueMappingError(
            f"{CATALOGUE_MAPPINGS_FILE}: 'by_commit' must be a boolean"
        )
    mappings: Dict[str, str] = {}
    for namespace, target in raw.items():
        if not isinstance(namespace, str) or not isinstance(target, str):
            raise CatalogueMappingError(
                f"{CATALOGUE_MAPPINGS_FILE}: 'mappings' must map namespaces "
                "to keys or source uris"
            )
        if not is_valid_namespace(namespace):
            raise CatalogueMappingError(
                f"invalid catalogue namespace {namespace!r}: [a-z0-9][a-z0-9-]*"
            )
        if namespace == RESERVED_CATALOGUE_NAME:
            raise CatalogueMappingError(
                f"the namespace {RESERVED_CATALOGUE_NAME!r} is reserved for "
                "the Granite.build project and cannot be mapped"
            )
        if not is_valid_target(target):
            raise CatalogueMappingError(
                f"invalid mapping target {target!r}: a local key or a source uri"
            )
        mappings[namespace] = target
    return mappings, by_commit
