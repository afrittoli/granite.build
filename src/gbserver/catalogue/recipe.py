#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A recipe's ``recipe.yaml``: the channel steps its builds resolve through.

A recipe is a directory with ``build.yaml``, an optional ``parameters.yaml``
and an optional ``recipe.yaml``.  The CLI sends ``recipe.yaml`` in the build
archive; the server reads it from the build directory
(:func:`install_recipe`) and applies the version ranges its ``steps:`` state
to the channel step lookups of that build.  Every other step resolves
through the space.

``recipe.yaml``::

    name: eval-smoke
    description: Quick accuracy and latency check of one model.
    steps:
      acme:eval/score@2: ">=2.3"

The top-level ``steps:`` mapping names, by channel-qualified reference
(``<channel>:<step>@<major>``), the steps the recipe takes from the channels
its space subscribes to, each with the version range the resolution must
satisfy.  When the recipe directory holds ``<recipe-name>.lock.yaml``
(:mod:`gbcommon.catalogue.lockfile`), its entries pin those references
exactly; the lock travels with the build archive, and a restart of the build
serves the copy the server stored on the first run
(``StoredBuild.recipe_lock``), never one read from the archive again.
"""

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml

from gbcommon.catalogue.lockfile import (
    LOCK_VERSION,
    LockEntry,
    LockError,
    LockFile,
    parse_lock,
    parse_ref,
)
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.semver_range import parse as parse_range

#: The file in a recipe directory, and in the build archive, read by the server.
RECIPE_FILE = "recipe.yaml"

_RECIPE_KEYS = frozenset({"name", "description", "steps"})
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


@dataclass(frozen=True)
class Recipe:
    """A parsed ``recipe.yaml``.

    Attributes:
        name: The recipe's name, used in messages and lineage.
        description: Free text.
        requirements: The version ranges its channel steps must satisfy,
            keyed by channel-qualified reference
            (``<channel>:<step>@<major>``).
        sha256: The hex digest of the ``recipe.yaml`` bytes the server read;
            empty for a recipe no file backs (a test fixture).
        unlocked: The references its lock file pins no entry for, sorted;
            a build whose recipe leaves references unlocked resolves them
            as an unlocked build, and says so in a validation warning.
    """

    name: str
    description: str
    requirements: Dict[str, str] = field(default_factory=dict)
    sha256: str = ""
    unlocked: Tuple[str, ...] = ()


def _parse_requirements(recipe: str, raw: Any) -> Dict[str, str]:
    """Validate the recipe's ``steps:`` channel requirements.

    Args:
        recipe: The recipe's name, for error messages.
        raw: The ``steps:`` value as loaded from YAML, or None.

    Returns:
        The requirements, keyed by channel-qualified reference
        (``<channel>:<step>@<major>``), each a version range string.

    Raises:
        CatalogueError: If ``raw`` is not a mapping, a reference is not a
            well-formed ``<channel>:<step>@<major>`` (validated with
            :func:`gbcommon.catalogue.lockfile.parse_ref`), or a range is
            not text the semver range parser accepts.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise CatalogueError(
            "recipe",
            f"recipe {recipe}: steps must be a mapping of "
            "<channel>:<step>@<major> to a version range",
        )
    requirements: Dict[str, str] = {}
    for ref, requirement in raw.items():
        try:
            parse_ref(ref, f"recipe {recipe}")
        except LockError as exc:
            raise CatalogueError("recipe", f"recipe {recipe}: {exc}") from exc
        if not isinstance(requirement, str) or not requirement:
            raise CatalogueError(
                "recipe",
                f"recipe {recipe}: the requirement of {ref!r} must be a "
                'version range string, e.g. ">=2.3,<3"',
            )
        try:
            parse_range(requirement)
        except ValueError as exc:
            raise CatalogueError(
                "recipe",
                f"recipe {recipe}: the requirement of {ref!r} is not a "
                f"version range: {exc}",
            ) from exc
        requirements[str(ref)] = requirement
    return requirements


def parse_recipe(raw: Any, sha256: str = "") -> Recipe:
    """Validate a loaded ``recipe.yaml``.

    Args:
        raw: The document as loaded from YAML.
        sha256: The hex digest of the file's bytes, kept on the recipe for
            lineage; empty when no file backs the document.

    Returns:
        The recipe.

    Raises:
        CatalogueError: If the recipe is malformed: unknown keys, a missing
            or invalid name, a bad description, or a ``steps:`` requirement
            whose reference or range is invalid.
    """
    if not isinstance(raw, dict):
        raise CatalogueError("recipe", f"{RECIPE_FILE} must be a mapping")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise CatalogueError(
            "recipe", f"{RECIPE_FILE}: invalid or missing recipe name {name!r}"
        )
    extra = sorted(set(raw) - _RECIPE_KEYS)
    if extra:
        raise CatalogueError("recipe", f"recipe {name}: unknown keys {extra}")
    requirements = _parse_requirements(name, raw.get("steps"))
    description = raw.get("description") or ""
    if not isinstance(description, str):
        raise CatalogueError("recipe", f"recipe {name}: description must be text")
    return Recipe(
        name=name,
        description=description,
        requirements=requirements,
        sha256=sha256,
    )


def read_recipe(build_dir: Path) -> Optional[Recipe]:
    """The recipe in ``build_dir``, or None when it has no ``recipe.yaml``.

    The digest of the file's bytes is kept on the recipe, so lineage can tell
    two local recipes of the same name apart.

    Raises:
        CatalogueError: If the file cannot be read or is malformed.
    """
    path = Path(build_dir) / RECIPE_FILE
    if not path.is_file():
        return None
    try:
        data = path.read_bytes()
        raw = yaml.safe_load(data.decode("utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise CatalogueError("recipe", f"cannot read {RECIPE_FILE}: {exc}") from exc
    return parse_recipe(raw, hashlib.sha256(data).hexdigest())


def lock_file_name(recipe_name: str) -> str:
    """The lock file of a recipe called ``recipe_name``."""
    return f"{recipe_name}.lock.yaml"


def read_recipe_lock(build_dir: Path, recipe_name: str) -> LockFile:
    """The recipe's lock file in ``build_dir``, or an empty lock.

    Args:
        build_dir: The recipe's (the build's) directory.
        recipe_name: The recipe's name, which names the file.

    Returns:
        The parsed lock; empty when the directory holds no lock file.

    Raises:
        CatalogueError: If the file cannot be read or does not follow the
            lock format.
    """
    path = Path(build_dir) / lock_file_name(recipe_name)
    if not path.is_file():
        return LockFile()
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise CatalogueError(
            "recipe",
            f"recipe {recipe_name}: cannot read {path.name}: {exc}",
        ) from exc
    try:
        return parse_lock(raw, source=path.name)
    except LockError as exc:
        raise CatalogueError("recipe", f"recipe {recipe_name}: {exc}") from exc


def lock_from_record(record: Dict[str, Dict[str, str]]) -> LockFile:
    """The lock a stored build recorded (``StoredBuild.recipe_lock``).

    Args:
        record: The stored record, ``{reference: {version, commit,
            content_hash, repository}}``.

    Returns:
        The lock it holds.

    Raises:
        CatalogueError: If the record does not follow the lock format.
    """
    try:
        return parse_lock(
            {"version": LOCK_VERSION, "steps": record or {}}, source="recorded lock"
        )
    except LockError as exc:
        raise CatalogueError(
            "recipe", f"the recorded lock is malformed: {exc}"
        ) from exc


def lock_record(lock: LockFile) -> Dict[str, Dict[str, str]]:
    """A lock as a storable record (``StoredBuild.recipe_lock``)."""
    return {
        ref: {
            "version": entry.version,
            "commit": entry.commit,
            "content_hash": entry.content_hash,
            "repository": entry.repository,
        }
        for ref, entry in lock.steps.items()
    }


def resolution_entries(
    record: Optional[Dict[str, Dict[str, str]]],
) -> Dict[str, LockEntry]:
    """A stored channel resolution as lock entries, by reference.

    Args:
        record: The stored record (``StoredBuild.channel_resolution``),
            ``{reference: {version, commit, content_hash, repository}}``.

    Returns:
        The entries, by reference; empty when the record is None.

    Raises:
        CatalogueError: If an entry of the record lacks a field.
    """
    entries: Dict[str, LockEntry] = {}
    for ref, entry in (record or {}).items():
        try:
            entries[str(ref)] = LockEntry(
                version=entry["version"],
                commit=entry["commit"],
                content_hash=entry["content_hash"],
                repository=entry["repository"],
            )
        except (KeyError, TypeError) as exc:
            raise CatalogueError(
                "recipe", f"the recorded channel resolution of {ref!r} is malformed"
            ) from exc
    return entries


def check_recipe_lock(recipe: Recipe, lock: LockFile, ranges: bool = True) -> None:
    """Refuse lock entries the recipe's ``steps:`` does not admit.

    A lock entry must pin a reference the recipe's ``steps:`` names, at a
    version inside the requirement it states for it — otherwise the lock
    would dodge the recipe.  A recipe without a ``steps:`` section (no
    requirements) names nothing, so none of its lock entries is refused.

    Args:
        recipe: The recipe the lock belongs to.
        lock: The recipe's lock.
        ranges: Whether to check the pinned versions against the
            requirements; False checks the references alone (the caller
            re-resolves the versions itself, as ``gb recipe lock`` does
            without ``--check``).

    Raises:
        CatalogueError: Naming the lock entry refused.
    """
    for ref in sorted(lock.steps):
        entry = lock.steps[ref]
        requirement = recipe.requirements.get(ref)
        if requirement is None:
            if recipe.requirements:
                raise CatalogueError(
                    "recipe",
                    f"recipe {recipe.name}: the lock pins {ref}, which the "
                    "recipe's steps: does not name; update the lock",
                )
            continue
        if ranges and not parse_range(requirement).matches(entry.version):
            raise CatalogueError(
                "recipe",
                f"recipe {recipe.name}: the lock pins {ref} {entry.version}, "
                f"outside the recipe's requirement {requirement}; update "
                "the lock",
            )


def install_recipe(
    build_dir: Path,
    recorded_lock: Optional[Dict[str, Dict[str, str]]] = None,
    recorded_resolution: Optional[Dict[str, Dict[str, str]]] = None,
) -> Optional[Recipe]:
    """Read the build's recipe and apply its channel requirements.

    The recipe's channel requirements and lock entries are set for the
    channel step lookups of this build
    (:meth:`SpaceURI.set_recipe_channels`); the lock entries are checked
    against the requirements first (:func:`check_recipe_lock`).  Beside
    them, the channel resolution an earlier attempt of this build recorded
    (``recorded_resolution``) pins its references the same way, so a retry
    or a restart of a build runs the versions its first resolution picked.
    A build without a recipe removes one a previous build on the thread
    left.

    Args:
        build_dir: The build's directory.
        recorded_lock: The lock entries an earlier run of this build
            recorded (``StoredBuild.recipe_lock``), served on a restart in
            place of the lock file the archive holds; None on a first run,
            which then reads ``<recipe-name>.lock.yaml`` from ``build_dir``.
        recorded_resolution: The channel resolution an earlier attempt of
            this build recorded (``StoredBuild.channel_resolution``), or
            None on a first run.

    Returns:
        The recipe installed, with its ``unlocked`` references (those its
        lock pins no entry for), or None.

    Raises:
        CatalogueError: If the recipe is malformed, a local recipe is
            refused on this server, its lock file (or the recorded lock)
            does not follow the lock format, a lock entry pins a reference
            the recipe's ``steps:`` does not name, at a version outside its
            requirement, or the directory holds a ``*.lock.yaml`` whose
            name does not match the recipe.
    """
    from gbcommon.uri.space import SpaceURI

    recorded = resolution_entries(recorded_resolution)
    recipe = read_recipe(build_dir)
    if recipe is None:
        SpaceURI.set_recipe_channels({}, {}, recorded=recorded)
        return None
    refusal = local_recipe_refusal(recipe)
    if refusal is not None:
        raise CatalogueError(recipe.name, refusal)
    _refuse_mismatched_lock_files(build_dir, recipe.name)
    # The lock a restart serves comes from server-side storage, never from
    # the archive the client controls; a first run reads the recipe's file.
    lock = (
        lock_from_record(recorded_lock)
        if recorded_lock
        else read_recipe_lock(build_dir, recipe.name)
    )
    check_recipe_lock(recipe, lock)
    unlocked = tuple(sorted(set(recipe.requirements) - set(lock.steps)))
    SpaceURI.set_recipe_channels(
        recipe.requirements, lock.steps, recorded=recorded, has_recipe=True
    )
    return Recipe(
        name=recipe.name,
        description=recipe.description,
        requirements=recipe.requirements,
        sha256=recipe.sha256,
        unlocked=unlocked,
    )


def _looks_like_a_recipe_lock(path: Path) -> bool:
    """Whether the file has the top-level keys of a recipe lock."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return False
    return isinstance(data, dict) and {"version", "steps"} <= data.keys()


def _refuse_mismatched_lock_files(build_dir: Path, recipe_name: str) -> None:
    """Refuse a ``*.lock.yaml`` whose name does not match the recipe.

    A lock file the recipe's name does not select would be silently
    ignored, and the build would resolve unlocked while looking locked.
    A file of that name without the keys of a recipe lock belongs to another
    tool and is left alone.

    Raises:
        CatalogueError: Naming the stray lock file, the recipe and the
            expected file name.
    """
    expected = lock_file_name(recipe_name)
    stray = sorted(
        path.name
        for path in Path(build_dir).glob("*.lock.yaml")
        if path.name != expected and _looks_like_a_recipe_lock(path)
    )
    if stray:
        raise CatalogueError(
            recipe_name,
            f"recipe {recipe_name!r}: the lock file {stray[0]!r} does not "
            f"match the recipe; expected {expected!r}",
        )


def local_recipe_refusal(recipe: Recipe) -> Optional[str]:
    """The refusal for a local recipe under ``refuse``, or None.

    ``catalogue_local_recipes: refuse`` turns local recipes off: a
    ``recipe.yaml`` is content the build's client submits with the build
    archive, so a build that carries one is refused when it is validated.
    A build without a recipe is not affected.

    Args:
        recipe: The build's recipe.

    Returns:
        The error message, or ``None`` when the recipe is allowed.
    """
    from gbserver.catalogue.settings import catalogue_settings

    if catalogue_settings().catalogue_local_recipes != "refuse":
        return None
    return (
        f"recipe {recipe.name}: local recipes are turned off on this server "
        "(catalogue_local_recipes: refuse); submit the build without a "
        "recipe.yaml"
    )
