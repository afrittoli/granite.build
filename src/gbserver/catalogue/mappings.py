#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A build's catalogue namespace mappings and the record of those it resolved.

The CLI writes the mappings into the build archive as
:data:`~gbcommon.catalogue.mappings.CATALOGUE_MAPPINGS_FILE`.  When a build is
created from its directory, :func:`install_build_mappings` reads that file
and sets the mappings on the catalogue pool step resolution uses.  Unlike step
overrides, mappings are accepted by any server: they only choose among the
space's verified catalogues, never add one.

The first run of a build records, in :data:`RESOLVED_MAPPINGS_FILE` inside the
stored build archive, the namespace each mapped reference resolved to
(:func:`write_resolved_mappings`); a restart reads the build's mappings file
again and resolves the same way.
"""

from pathlib import Path
from typing import Dict, Tuple

import yaml

from gbcommon.catalogue.mappings import (
    CATALOGUE_MAPPINGS_FILE,
    CatalogueMappingError,
    load_catalogue_mappings,
)
from gbcommon.catalogue.source import canonical_source, same_source
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.pool import CataloguePool
from gbserver.catalogue.resolver import CatalogueResolver
from gbserver.catalogue.settings import catalogue_settings
from gbserver.catalogue.pool import catalogue_key
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: The file in the stored build archive that holds the namespaces a mapping
#: chose the catalogue of on the build's first run, each
#: ``{target, origin}``.
RESOLVED_MAPPINGS_FILE = "gb-resolved-mappings.yaml"


def read_catalogue_mappings(build_dir: Path) -> Tuple[Dict[str, str], bool]:
    """The mappings in ``build_dir``, or empty ones when it has no file.

    Raises:
        CatalogueError: If the mappings file cannot be read or is malformed.
    """
    path = Path(build_dir) / CATALOGUE_MAPPINGS_FILE
    if not path.is_file():
        return {}, False
    try:
        mappings, by_commit = load_catalogue_mappings(
            path.read_text(encoding="utf-8")
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise CatalogueError(
            "catalogue-mappings",
            f"cannot read {CATALOGUE_MAPPINGS_FILE}: {exc}",
        ) from exc
    except CatalogueMappingError as exc:
        raise CatalogueError("catalogue-mappings", str(exc)) from exc
    return mappings, by_commit


def _merge_mappings(
    run_mappings: Dict[str, str], space_mappings: Dict[str, str]
) -> Dict[str, str]:
    """Merge run and space mappings: run takes precedence over space."""
    merged = dict(space_mappings or {})
    merged.update(run_mappings or {})
    return merged


def _resolve_mapping_target(
    pool: CataloguePool, namespace: str, target: str
) -> Tuple[Dict[str, str], str]:
    """Resolve a mapping target to a specific candidate entry.

    Returns:
        Tuple of (candidate_entry_key, candidate_source_uri) for the matched candidate.

    Raises:
        CatalogueError: If target matches no candidate or matches multiple candidates.
    """
    # Find all candidates whose record names this namespace
    candidates = []
    for entry in pool.entries:
        if pool._namespace_of(entry) == namespace:
            candidates.append(entry)

    if not candidates:
        raise CatalogueError(
            namespace,
            f"space {pool.resolver.space_name or '(unnamed)'} has no catalogue {namespace!r}",
            "",
            "",
        )

    # Match target against candidates
    matched = []
    target_is_uri = "://" in target and not any(
        c.isspace() or c == "\\" or ord(c) < 0x20 for c in target
    )

    for entry in candidates:
        if target_is_uri:
            # Match by source URI
            try:
                entry_source = canonical_source(entry.uri)
                if same_source(entry_source, target):
                    matched.append(entry)
            except ValueError:
                pass
        else:
            # Match by local key
            if catalogue_key(entry) == target:
                matched.append(entry)

    if not matched:
        candidate_names = ", ".join(c.key or c.uri for c in candidates)
        raise CatalogueError(
            namespace,
            f"mapping {namespace}={target!r}: no catalogue named {namespace!r} with that "
            f"key or source in space {pool.resolver.space_name or '(unnamed)'} "
            f"({candidate_names})",
            "",
            "",
        )

    if len(matched) > 1:
        matched_names = ", ".join(c.key or c.uri for c in matched)
        raise CatalogueError(
            namespace,
            f"mapping {namespace}={target!r} matches multiple catalogues "
            f"in space {pool.resolver.space_name or '(unnamed)'} ({matched_names})",
            "",
            "",
        )

    entry = matched[0]
    return catalogue_key(entry), canonical_source(entry.uri)


def install_catalogue_mappings(
    pool: CataloguePool,
    run_mappings: Dict[str, str],
    space_mappings: Dict[str, str],
    by_commit: bool = False,
) -> CataloguePool:
    """Return a pool that resolves namespaces through the given mappings.

    Run mappings (from the build's ``--catalogue`` flags) take precedence over
    space catalogue_mappings. A target that matches no candidate of that
    namespace is an error naming the namespace, the target and the candidates.
    A namespace with several candidates and no mapping keeps the part-1 refusal.

    Args:
        pool: The catalogue pool to add mappings to.
        run_mappings: Mappings from ``--catalogue`` flags, ``{namespace: target}``.
        space_mappings: Space default mappings from ``catalogue_mappings:``.
        by_commit: Whether ``--disambiguate-by-commit`` was given.

    Returns:
        A new pool with the merged mappings in force.

    Raises:
        CatalogueError: If a mapping target matches no candidate or matches
            multiple candidates.
    """
    merged = _merge_mappings(run_mappings, space_mappings)

    # Validate each mapping target against the pool's candidates
    for namespace, target in merged.items():
        _resolve_mapping_target(pool, namespace, target)

    # Return a new pool with the merged mappings.  The space's own defaults
    # are set on it so a resolved mapping can name its origin (run flag or
    # space default); with_mappings never mutates the pool it derives from.
    mapped = pool.without_mappings().with_mappings(merged, by_commit)
    mapped.space_mappings = dict(space_mappings or {})
    return mapped


def record_resolved_mappings(pool: CataloguePool) -> Dict[str, Dict[str, str]]:
    """Return the namespaces a mapping chose the catalogue of.

    Returns:
        ``{namespace: {target, origin}}`` for every namespace a mapping
        (``run-flag``, ``space-default``) or ``--disambiguate-by-commit``
        (``commit``) chose the catalogue of.  Empty while no mapping was
        used.
    """
    return {
        namespace: {"target": resolved["target"], "origin": resolved["origin"]}
        for namespace, resolved in pool.resolved_mappings().items()
    }


def install_build_mappings(build_dir: Path) -> Dict[str, str]:
    """Read the build's namespace mappings and set them on the pool in force.

    The build's mappings (its ``--catalogue`` flags) are applied to the
    catalogue pool of the space in force on this thread (``SpaceURI``) with
    :func:`install_catalogue_mappings`, the space's own
    ``catalogue_mappings:`` as space defaults, so run mappings win over them.
    A build without mappings resets the pool to the space's defaults,
    removing any a previous build on the thread left.

    Args:
        build_dir: The build's directory.

    Returns:
        The mappings that were installed.

    Raises:
        CatalogueError: If the mappings file is malformed, or a merged
            mapping's target matches no candidate of its namespace.  Never
            because of the server's mode: mappings are accepted on production
            servers.
    """
    from gbcommon.uri.space import SpaceURI

    mappings, by_commit = read_catalogue_mappings(build_dir)
    current = SpaceURI.current_catalogues()
    if not mappings and not by_commit:
        if current is not None and (current.mappings or current.by_commit):
            # Reset to the space's own defaults: without_mappings() drops
            # what is in force (a previous build's run flags over the space's
            # defaults) and with_mappings({}) layers the defaults back.
            SpaceURI.set_catalogues(current.without_mappings().with_mappings({}))
        return {}
    if current is None:
        # The space pins no catalogue: the mappings can only be validated
        # against no candidates, which names the namespace in the error.
        current = CataloguePool([], CatalogueResolver(catalogue_settings()))
    SpaceURI.set_catalogues(
        install_catalogue_mappings(
            current, mappings, current.space_mappings, by_commit=by_commit
        )
    )
    return mappings


def write_resolved_mappings(build_dir: Path) -> bool:
    """Write the namespaces the thread's pool resolved, once per build.

    Called after the build was created, when its steps have resolved.  Does
    nothing when the build directory already holds a record (a restart keeps
    the first run's) or no mapping was used.

    Args:
        build_dir: The build's directory, as extracted from its archive.

    Returns:
        Whether a record was written; the caller then stores the directory
        back as the build's archive.
    """
    from gbcommon.uri.space import SpaceURI

    path = Path(build_dir) / RESOLVED_MAPPINGS_FILE
    if path.exists():
        return False
    pool = SpaceURI.current_catalogues()
    resolved = record_resolved_mappings(pool) if pool is not None else {}
    if not resolved:
        return False
    path.write_text(yaml.safe_dump(resolved, sort_keys=True), encoding="utf-8")
    return True
