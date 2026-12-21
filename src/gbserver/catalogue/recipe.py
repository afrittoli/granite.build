#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A recipe's ``recipe.yaml``: the catalogue releases its steps come from.

A recipe is a directory with ``build.yaml``, an optional ``parameters.yaml``
and an optional ``recipe.yaml``.  The CLI sends ``recipe.yaml`` in the build
archive; the server reads it from the build directory
(:func:`install_recipe`) and pins the steps it lists to the releases it names,
for that build only.  Every other step resolves through the space.

``recipe.yaml``::

    name: eval-smoke
    description: Quick accuracy and latency check of one model.
    catalogues:
      - name: acme-eval
        uri: git+https://host/acme/eval-steps.git
        version: 1.0.0
        commit: <40 hex>
        steps: [eval/toy-accuracy@1, eval/toy-latency@1]
    steps:
      acme:eval/score@2: ">=2.3"

A PyPI pin also gives ``digest`` (the wheel's sha256); its ``uri`` names the
version, an OCI pin's ``uri`` the digest.

A recipe may pin only catalogue uris its space lists (PyPI and OCI uris are
matched without their ``==<version>`` or ``@<digest>``).  The release it pins is
opened as the space's entry for that uri with the recipe's version and commit
(and, for PyPI or OCI, the recipe's uri and digest),
so the server's host allowlist, record sources, signers, policy, approvals and
the space's credential apply as they do to the space's own pin.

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
    LockFile,
    LockError,
    parse_lock,
    parse_ref,
)
from gbserver.catalogue.config import CatalogueEntry, check_bundle_pin
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.semver_range import parse as parse_range

#: The file in a recipe directory, and in the build archive, read by the server.
RECIPE_FILE = "recipe.yaml"

_RECIPE_KEYS = frozenset({"name", "description", "catalogues", "steps"})
_PIN_KEYS = frozenset({"name", "uri", "version", "commit", "digest", "steps", "catalogue", "source"})
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_STEP_RE = re.compile(r"([a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*)*)@([0-9]+)")


@dataclass(frozen=True)
class RecipePin:
    """One catalogue release a recipe pins, and the steps it takes from it.

    Attributes:
        entry: The catalogue, uri, version and commit as the recipe gives them.
        steps: Step name to the major the recipe pins.
    """

    entry: CatalogueEntry
    steps: Tuple[Tuple[str, int], ...]


@dataclass(frozen=True)
class Recipe:
    """A parsed ``recipe.yaml``.

    Attributes:
        name: The recipe's name, used in messages and lineage.
        description: Free text.
        pins: The catalogue releases it pins, in file order.
        requirements: The version ranges its channel steps must satisfy,
            keyed by channel-qualified reference
            (``<channel>:<step>@<major>``).
        sha256: The hex digest of the ``recipe.yaml`` bytes the server read;
            empty for a recipe no file backs (a test fixture).
        source: Where the recipe came from, ``local`` (a ``recipe.yaml``
            submitted with the build) or ``pinned`` (a recipe pinned from a
            repository); lineage and the ``catalogue_local_recipes`` setting
            read it.
    """

    name: str
    description: str
    pins: Tuple[RecipePin, ...]
    requirements: Dict[str, str] = field(default_factory=dict)
    sha256: str = ""
    source: str = "local"

    def step_pin(self, step: str) -> Optional[Tuple[RecipePin, int]]:
        """The pin that holds ``step`` and the major it pins, or None."""
        for pin in self.pins:
            for name, major in pin.steps:
                if name == step:
                    return pin, major
        return None

    def steps(self) -> Dict[str, int]:
        """Every pinned step name and its major."""
        return {name: major for pin in self.pins for name, major in pin.steps}


def _fail(
    recipe: str, catalogue: str, reason: str, version: str = "", commit: str = ""
):
    return CatalogueError(catalogue, f"recipe {recipe}: {reason}", version, commit)


def _parse_pin(
    recipe: str, index: int, item: Any, development_server: Optional[bool]
) -> RecipePin:
    if not isinstance(item, dict):
        raise _fail(recipe, f"#{index}", "a catalogues entry must be a mapping")
    label = str(item.get("name") or f"#{index}")
    if "credential" in item:
        raise _fail(
            recipe,
            label,
            "a recipe cannot name a credential; the space's own pin of the "
            "uri supplies it",
        )
    if "branch" in item:
        raise _fail(recipe, label, "a recipe pins releases; branch is not accepted")
    extra = sorted(set(item) - _PIN_KEYS)
    if extra:
        raise _fail(recipe, label, f"unknown keys in catalogues entry: {extra}")
    uri = str(item.get("uri") or "")
    is_file = uri.startswith("file:")
    version = item.get("version")
    commit = item.get("commit")
    if not is_file:
        if not version:
            raise _fail(recipe, label, f"catalogue {label} pins no version")
        if not commit:
            raise _fail(
                recipe,
                label,
                f"catalogue {label} pins no commit; run gb recipe update",
                str(version),
            )
    elif development_server is False:
        raise _fail(
            recipe,
            label,
            f"catalogue {label}: file:// catalogues are accepted only by a "
            "development server",
        )
    fields = {"name": item.get("name"), "uri": uri}
    if not is_file:
        fields.update(version=str(version), commit=str(commit))
    if item.get("digest"):
        fields["digest"] = str(item["digest"])
    if item.get("catalogue"):
        fields["catalogue"] = str(item["catalogue"])
    if item.get("source"):
        fields["source"] = str(item["source"])
    try:
        entry = CatalogueEntry.model_validate(fields)
    except ValueError as exc:
        raise _fail(recipe, label, f"invalid catalogues entry: {exc}") from exc
    if entry.scheme in ("pypi", "oci"):
        try:
            check_bundle_pin(entry)
        except CatalogueError as exc:
            raise _fail(recipe, label, exc.reason, entry.version, entry.commit) from exc
    raw_steps = item.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise _fail(recipe, label, f"catalogue {label} must list steps as name@major")
    steps = []
    for raw in raw_steps:
        match = _STEP_RE.fullmatch(str(raw)) if isinstance(raw, str) else None
        if match is None:
            raise _fail(
                recipe,
                label,
                f"step {raw!r} of catalogue {label} must be name@major, "
                "e.g. eval/toy-accuracy@1",
            )
        steps.append((match.group(1), int(match.group(2))))
    return RecipePin(entry=entry, steps=tuple(steps))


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
                "version range string, e.g. \">=2.3,<3\"",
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


def parse_recipe(
    raw: Any, development_server: Optional[bool] = None, sha256: str = ""
) -> Recipe:
    """Validate a loaded ``recipe.yaml``.

    Args:
        raw: The document as loaded from YAML.
        development_server: Whether the server reading it is a development
            server; a ``file://`` pin is refused when False.  None (the CLI)
            does not check.
        sha256: The hex digest of the file's bytes, kept on the recipe for
            lineage; empty when no file backs the document.

    Returns:
        The recipe.

    Raises:
        CatalogueError: If the recipe is malformed: unknown keys, a
            ``credential`` or ``branch``, a git pin without version or commit,
            a step not written ``name@major``, a step pinned twice, a
            duplicate catalogue name, or a ``steps:`` requirement whose
            reference or range is invalid.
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
    catalogues = raw.get("catalogues") or []
    if not isinstance(catalogues, list):
        raise CatalogueError("recipe", f"recipe {name}: catalogues must be a list")
    pins = []
    names: set = set()
    seen: Dict[str, str] = {}
    for index, item in enumerate(catalogues):
        pin = _parse_pin(name, index, item, development_server)
        if pin.entry.name in names:
            raise _fail(name, pin.entry.name, "duplicate catalogue name")
        names.add(pin.entry.name)
        for step, major in pin.steps:
            if step in seen:
                raise _fail(
                    name,
                    pin.entry.name,
                    f"step {step} is pinned twice (also in catalogue {seen[step]})",
                    pin.entry.version,
                    pin.entry.commit,
                )
            seen[step] = pin.entry.name
        pins.append(pin)
    return Recipe(
        name=name,
        description=description,
        pins=tuple(pins),
        requirements=requirements,
        sha256=sha256,
    )


def read_recipe(
    build_dir: Path, development_server: Optional[bool] = None
) -> Optional[Recipe]:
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
    return parse_recipe(
        raw, development_server, hashlib.sha256(data).hexdigest()
    )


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
        raise CatalogueError("recipe", f"the recorded lock is malformed: {exc}") from exc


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


def install_recipe(
    build_dir: Path,
    recorded_lock: Optional[Dict[str, Dict[str, str]]] = None,
) -> Optional[Recipe]:
    """Read the build's recipe and pin its steps for this build.

    The recipe is added to the catalogue pool of the space in force on this
    thread (``SpaceURI``), and its channel requirements and lock entries are
    set for the channel step lookups of this build
    (:meth:`SpaceURI.set_recipe_channels`).  A build without a recipe
    removes one a previous build on the thread left.

    Args:
        build_dir: The build's directory.
        recorded_lock: The lock entries an earlier run of this build
            recorded (``StoredBuild.recipe_lock``), served on a restart in
            place of the lock file the archive holds; None on a first run,
            which then reads ``<recipe-name>.lock.yaml`` from ``build_dir``.

    Returns:
        The recipe installed, or None.

    Raises:
        CatalogueError: If the recipe is malformed, it pins catalogues while
            this server has catalogues disabled or the space lists none, it
            pins a uri the space does not list, or its lock file (or the
            recorded lock) does not follow the lock format.
    """
    from gbcommon.uri.space import SpaceURI
    from gbserver.catalogue.settings import catalogue_settings

    settings = catalogue_settings()
    recipe = read_recipe(build_dir, settings.development_server)
    current = SpaceURI.current_catalogues()
    if recipe is None:
        if current is not None and current.recipe is not None:
            SpaceURI.set_catalogues(current.without_recipe())
        SpaceURI.set_recipe_channels({}, {})
        return None
    refusal = local_recipe_refusal(recipe)
    if refusal is not None:
        # Refused here too, so a recipe with no pins (never installed in the
        # pool, so never seen by build validation) is refused as well.
        raise CatalogueError(recipe.name, refusal)
    # The lock a restart serves comes from server-side storage, never from
    # the archive the client controls; a first run reads the recipe's file.
    lock = (
        lock_from_record(recorded_lock)
        if recorded_lock
        else read_recipe_lock(build_dir, recipe.name)
    )
    SpaceURI.set_recipe_channels(recipe.requirements, lock.steps)
    if not recipe.pins:
        if current is not None:
            SpaceURI.set_catalogues(current.without_recipe())
        return recipe
    first = recipe.pins[0].entry
    if not settings.catalogues_enabled:
        raise _fail(
            recipe.name,
            first.name,
            "the recipe pins catalogues, but this server has catalogues_enabled off",
        )
    if current is None or not current.entries:
        raise _fail(
            recipe.name,
            first.name,
            f"the recipe pins {first.uri}, but the space lists no catalogues",
        )
    SpaceURI.set_catalogues(current.with_recipe(recipe))
    return recipe


def local_recipe_refusal(recipe: Recipe) -> Optional[str]:
    """The refusal for a local recipe under ``refuse``, or None.

    ``catalogue_local_recipes: refuse`` turns local recipes off: a
    ``recipe.yaml`` submitted with the build is unpinned content, so a build
    that carries one is refused when it is validated.  A recipe pinned from a
    repository and a build without a recipe are not affected.

    Args:
        recipe: The build's recipe.

    Returns:
        The error message, or ``None`` when the recipe is allowed.
    """
    from gbserver.catalogue.settings import catalogue_settings

    if catalogue_settings().catalogue_local_recipes != "refuse":
        return None
    if recipe.source != "local":
        return None
    return (
        f"recipe {recipe.name}: local recipes are turned off on this server "
        "(catalogue_local_recipes: refuse); use a recipe pinned from a "
        "repository"
    )
