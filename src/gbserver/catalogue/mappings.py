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
(:func:`write_resolved_mappings`); a restart reads the record back
(:func:`install_recorded_mappings`) and resolves each recorded namespace the
same way, even when the space's defaults changed in between.  The first run's
record is never overwritten: a restart that resolves differently logs a
warning and writes its own mappings beside it, as
``gb-resolved-mappings.restart-<n>.yaml``.
"""

from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

from gbcommon.catalogue.mappings import (
    CATALOGUE_MAPPINGS_FILE,
    CatalogueMappingError,
    load_catalogue_mappings,
)
from gbcommon.catalogue.source import canonical_source
from gbserver.catalogue.config import CatalogueEntry
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.pool import (
    CataloguePool,
    catalogue_key,
    mapping_target_matches,
)
from gbserver.catalogue.resolver import CatalogueResolver
from gbserver.catalogue.settings import catalogue_settings
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: The file in the stored build archive that holds the namespaces a mapping
#: chose the catalogue of on the build's first run, each
#: ``{target, origin}``.
RESOLVED_MAPPINGS_FILE = "gb-resolved-mappings.yaml"


def _restart_record_path(build_dir: Path, n: int) -> Path:
    """The path of the ``n``-th restart's mappings record in ``build_dir``."""
    stem = RESOLVED_MAPPINGS_FILE[: -len(".yaml")]
    return Path(build_dir) / f"{stem}.restart-{n}.yaml"


def _next_restart_record(build_dir: Path) -> Path:
    """The first free ``gb-resolved-mappings.restart-<n>.yaml`` in ``build_dir``."""
    n = 1
    while _restart_record_path(build_dir, n).exists():
        n += 1
    return _restart_record_path(build_dir, n)


def read_resolved_mappings(build_dir: Path) -> Dict[str, Dict[str, str]]:
    """The resolved-mappings record in ``build_dir``, or empty when it has none.

    Raises:
        CatalogueError: If the record cannot be read or is malformed.
    """
    path = Path(build_dir) / RESOLVED_MAPPINGS_FILE
    if not path.is_file():
        return {}
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise CatalogueError(
            "resolved-mappings", f"cannot read {RESOLVED_MAPPINGS_FILE}: {exc}"
        ) from exc
    if not isinstance(loaded, dict) or not all(
        isinstance(record, dict)
        and isinstance(record.get("target"), str)
        and isinstance(record.get("origin"), str)
        for record in loaded.values()
    ):
        raise CatalogueError(
            "resolved-mappings",
            f"{RESOLVED_MAPPINGS_FILE} must be a mapping of namespace to "
            "{target, origin}",
        )
    return loaded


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


def _mapping_choice(
    pool: CataloguePool, namespace: str, target: str
) -> Optional[CatalogueEntry]:
    """The one candidate of ``namespace`` that ``target`` names, or None.

    Uses the matcher the pool's lookup shares, so a local key and a source
    uri naming the same entry resolve to it.  None when the target names no
    candidate or several: the mapping's own validation reports that.
    """
    matched = [
        entry
        for entry in _namespace_candidates(pool, namespace)
        if mapping_target_matches(entry, target, pool._record(entry).source)
    ]
    return matched[0] if len(matched) == 1 else None


def _merge_mappings(
    run_mappings: Dict[str, str],
    space_mappings: Dict[str, str],
    pool: CataloguePool,
    by_commit: bool = False,
    locked: bool = False,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Merge run and space mappings: run takes precedence over space.

    Returns:
        ``(merged, origins)``: the effective ``{namespace: target}`` and the
        dict each value came from, ``run-flag`` or ``space-default``.

    Raises:
        CatalogueError: If mappings are locked (the space's
            ``catalogue_mappings_locked:`` or the server-wide setting) and the
            build tries to choose a catalogue itself: a run mapping for a
            namespace the space has no default for, a run mapping that
            resolves to a different entry than the space's default (compared
            through the shared matcher, so a key and a uri naming the same
            entry are equal), or ``--disambiguate-by-commit``.
    """
    space = dict(space_mappings or {})
    run = dict(run_mappings or {})
    if locked or catalogue_settings().catalogue_mappings_locked:
        space_name = pool.resolver.space_name or "(unnamed)"
        if by_commit:
            raise CatalogueError(
                "catalogue-mappings",
                "catalogue mappings are locked: space "
                f"{space_name} locks catalogue mappings, so "
                "--disambiguate-by-commit is not allowed",
            )
        for namespace, target in run.items():
            if namespace not in space:
                raise CatalogueError(
                    namespace,
                    "catalogue mappings are locked: space "
                    f"{space_name} locks catalogue mappings and has no default "
                    f"for {namespace!r}, so a build cannot map it with "
                    f"--catalogue {namespace}={target!r}",
                )
            chosen = _mapping_choice(pool, namespace, target)
            default = _mapping_choice(pool, namespace, space[namespace])
            if chosen is not None and default is not None and chosen != default:
                raise CatalogueError(
                    namespace,
                    f"catalogue mappings are locked: run mapping "
                    f"{namespace}={target!r} resolves to catalogue "
                    f"{chosen.key or chosen.uri}, not the space default "
                    f"{namespace}={space[namespace]!r} "
                    f"({default.key or default.uri})",
                )
    merged = dict(space)
    merged.update(run)
    origins = {namespace: "space-default" for namespace in space}
    origins.update({namespace: "run-flag" for namespace in run})
    return merged, origins


def _namespace_candidates(
    pool: CataloguePool, namespace: str
) -> List[CatalogueEntry]:
    """The space's entries whose record names ``namespace``."""
    return [entry for entry in pool.entries if pool._namespace_of(entry) == namespace]


def _resolve_mapping_target(
    pool: CataloguePool,
    namespace: str,
    target: str,
    candidates: Optional[List[CatalogueEntry]] = None,
) -> Tuple[str, str]:
    """Resolve a mapping target to a specific candidate entry.

    Args:
        pool: The space's catalogue pool.
        namespace: The namespace being mapped.
        target: The mapping target (local key or source URI).
        candidates: The namespace's candidates, when already computed.

    Returns:
        Tuple of (candidate_entry_key, candidate_source_uri) for the matched candidate.

    Raises:
        CatalogueError: If target matches no candidate, matches multiple
            candidates, or names a catalogue whose record only verified
            under ``warn``.
    """
    if candidates is None:
        candidates = _namespace_candidates(pool, namespace)

    if not candidates:
        raise CatalogueError(
            namespace,
            f"space {pool.resolver.space_name or '(unnamed)'} has no catalogue {namespace!r}",
            "",
            "",
        )

    # One matcher, shared with the pool's lookup: local key, canonical uri,
    # the entry's source pin, and the release record's signed source.
    matched = [
        entry
        for entry in candidates
        if mapping_target_matches(entry, target, pool._record(entry).source)
    ]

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
    refusal = pool._mapping_verification_error(entry)
    if refusal:
        raise CatalogueError(
            namespace,
            f"mapping {namespace}={target!r} chooses catalogue "
            f"{entry.key or entry.uri!r}, which is only accepted under policy "
            f"warn: {refusal}",
            entry.version,
            entry.commit,
        )
    return catalogue_key(entry), canonical_source(entry.uri)


def install_catalogue_mappings(
    pool: CataloguePool,
    run_mappings: Dict[str, str],
    space_mappings: Dict[str, str],
    by_commit: bool = False,
    locked: bool = False,
) -> CataloguePool:
    """Return a pool that resolves namespaces through the given mappings.

    Run mappings (from the build's ``--catalogue`` flags) take precedence over
    space catalogue_mappings. A target that matches no candidate of that
    namespace is an error naming the namespace, the target and the candidates.
    A namespace with several candidates and no mapping keeps the part-1 refusal.
    A space default for a namespace no catalogue names is stale: it is logged
    and ignored, unless the build itself maps that namespace.

    Args:
        pool: The catalogue pool to add mappings to.
        run_mappings: Mappings from ``--catalogue`` flags, ``{namespace: target}``.
        space_mappings: Space default mappings from ``catalogue_mappings:``.
        by_commit: Whether ``--disambiguate-by-commit`` was given.
        locked: Whether the space's ``catalogue_mappings_locked:`` applies.

    Returns:
        A new pool with the merged mappings in force.

    Raises:
        CatalogueError: If a mapping target matches no candidate or matches
            multiple candidates, if a mapping chooses a catalogue that only
            verified under ``warn``, or if mappings are locked and the build
            tries to choose a catalogue itself (a run mapping for a namespace
            without a space default or naming another entry than the default,
            or ``--disambiguate-by-commit``).
    """
    merged, origins = _merge_mappings(
        run_mappings,
        space_mappings,
        pool,
        by_commit=by_commit,
        locked=locked or pool.mappings_locked,
    )

    # Validate the mappings that can apply.  A stale space default for a
    # namespace no catalogue names must not fail the build; a run mapping is
    # the build's own request, so it still does.
    for namespace, target in merged.items():
        candidates = _namespace_candidates(pool, namespace)
        if not candidates and namespace not in (run_mappings or {}):
            logger.warning(
                "space %s maps catalogue namespace %r but no catalogue has "
                "that name; ignoring the mapping",
                pool.resolver.space_name or "(unnamed)",
                namespace,
            )
            continue
        _resolve_mapping_target(pool, namespace, target, candidates)

    # Return a new pool with the merged mappings.  The space's own defaults
    # are set on it so a resolved mapping can name its origin (run flag or
    # space default); with_mappings never mutates the pool it derives from.
    mapped = pool.without_mappings().with_mappings(
        merged, by_commit, origins=origins
    )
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
            current,
            mappings,
            current.space_mappings,
            by_commit=by_commit,
            locked=current.mappings_locked,
        )
    )
    return mappings


def install_recorded_mappings(build_dir: Path) -> Dict[str, Dict[str, str]]:
    """Serve the namespace mappings an earlier run of this build recorded.

    A restart re-resolves the build's mappings against the space as it is
    now; when the space's defaults or catalogues changed since the first
    run, that would resolve differently than the first run did.  The record
    the first run left in :data:`RESOLVED_MAPPINGS_FILE` names the catalogue
    each mapped namespace chose; this installs those targets as the
    mappings in force, so every run of one build resolves the same way.  The
    recorded-commits record does the same for branch pins (see
    :func:`install_recorded_commits`).

    Args:
        build_dir: The build's directory, as extracted from its archive.

    Returns:
        The record that was applied (empty when there was none).

    Raises:
        CatalogueError: If the record cannot be read, or a recorded target
            no longer names exactly one candidate of its namespace (its
            catalogue left the space), or the space locks mappings and the
            recorded target is no longer what the lock allows.
    """
    from gbcommon.uri.space import SpaceURI

    recorded = read_resolved_mappings(build_dir)
    if not recorded:
        return {}
    current = SpaceURI.current_catalogues()
    if current is None:
        logger.warning(
            "the build holds a %s but the space pins no catalogue; the "
            "recorded mappings cannot be served",
            RESOLVED_MAPPINGS_FILE,
        )
        return recorded
    targets = {namespace: record["target"] for namespace, record in recorded.items()}
    origins = {namespace: record["origin"] for namespace, record in recorded.items()}
    # Validate the recorded targets like any mapping: each must still name
    # one candidate of its namespace, and the space's lock, when it has one,
    # must still allow it.
    mapped = install_catalogue_mappings(
        current,
        targets,
        current.space_mappings,
        by_commit=current.by_commit,
        locked=current.mappings_locked,
    )
    # Keep the first run's origins (run-flag, space-default or commit), so a
    # restart that resolves the same way records the same way.
    SpaceURI.set_catalogues(
        mapped.without_mappings().with_mappings(
            targets, by_commit=mapped.by_commit, origins=origins
        )
    )
    logger.info("serving the namespace mappings recorded by an earlier run")
    return recorded


def write_resolved_mappings(build_dir: Path) -> bool:
    """Write the namespaces the thread's pool resolved, keeping any record.

    Called after the build was created, when its steps have resolved.  On a
    first run the record is written new.  A restart that resolves the same
    way writes nothing; one that resolves differently (the space's defaults
    changed) keeps the first run's record — the history of what the build
    used — logs a warning and writes its own mappings beside it, as
    ``gb-resolved-mappings.restart-<n>.yaml``.  A client-supplied record
    never gets here: it is removed when the archive is extracted.  Does
    nothing when no mapping was used.

    Args:
        build_dir: The build's directory, as extracted from its archive.

    Returns:
        Whether a record was written; the caller then stores the directory
        back as the build's archive.
    """
    from gbcommon.uri.space import SpaceURI

    path = Path(build_dir) / RESOLVED_MAPPINGS_FILE
    pool = SpaceURI.current_catalogues()
    resolved = record_resolved_mappings(pool) if pool is not None else {}
    if not resolved:
        return False
    if path.is_file():
        try:
            previous = read_resolved_mappings(build_dir)
        except CatalogueError as exc:
            logger.warning("%s; overwriting the unreadable record", exc)
        else:
            if previous == resolved:
                return False
            side = _next_restart_record(build_dir)
            logger.warning(
                "this run resolved the mapped namespaces differently than "
                "the record an earlier run of this build left in %s "
                "(earlier: %s, this run: %s); keeping the earlier run's "
                "record and writing this run's mappings to %s",
                RESOLVED_MAPPINGS_FILE,
                previous,
                resolved,
                side.name,
            )
            side.write_text(yaml.safe_dump(resolved, sort_keys=True), encoding="utf-8")
            return True
    path.write_text(yaml.safe_dump(resolved, sort_keys=True), encoding="utf-8")
    return True


def drop_client_resolved_mappings(build_dir: Path) -> bool:
    """Remove a client-supplied resolved-mappings record from ``build_dir``.

    The record in :data:`RESOLVED_MAPPINGS_FILE` is the server's own, written
    by :func:`write_resolved_mappings` once a build's steps have resolved; one
    a client put in the build archive is never trusted.  Every site that
    extracts a build archive a client may have made calls this.  The runner
    itself skips it when a build is re-run: the record in the stored archive
    is then the server's own (the build's first extraction dropped any
    client-supplied one), and the restart reads it back
    (:func:`install_recorded_mappings`).

    Args:
        build_dir: The build's directory, as extracted from its archive.

    Returns:
        Whether a record was removed.
    """
    path = Path(build_dir) / RESOLVED_MAPPINGS_FILE
    if not path.is_file():
        return False
    logger.info(
        "dropping a client-supplied %s from the extracted build directory",
        RESOLVED_MAPPINGS_FILE,
    )
    path.unlink()
    return True
