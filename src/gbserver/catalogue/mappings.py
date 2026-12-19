#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A build's catalogue namespace mappings and the record of those it resolved.

The CLI writes the mappings into the build archive as
:data:`~gbcommon.catalogue.mappings.CATALOGUE_MAPPINGS_FILE`.  When a build is
created from its directory, :func:`install_catalogue_mappings` reads that file
and sets the mappings on the catalogue pool step resolution uses.  Unlike step
overrides, mappings are accepted by any server: they only choose among the
space's verified catalogues, never add one.

The first run of a build records, in :data:`RESOLVED_MAPPINGS_FILE` inside the
stored build archive, the namespace each mapped reference resolved to
(:func:`record_resolved_mappings`); a restart reads the build's mappings file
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
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.pool import CataloguePool
from gbserver.catalogue.resolver import CatalogueResolver
from gbserver.catalogue.settings import catalogue_settings
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: The file in the stored build archive that holds the namespaces the build's
#: references resolved to on its first run, each
#: ``{key, source, origin, target}``.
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


def install_catalogue_mappings(build_dir: Path) -> Dict[str, str]:
    """Read the build's namespace mappings and set them on the pool in force.

    The mappings are added to the catalogue pool of the space in force on
    this thread (``SpaceURI``), or to a pool of their own when the space pins
    no catalogue.  A build without mappings removes any a previous build on
    the thread left.

    Args:
        build_dir: The build's directory.

    Returns:
        The mappings that were installed.

    Raises:
        CatalogueError: If the mappings file is malformed.  Never because of
            the server's mode: mappings are accepted on production servers.
    """
    from gbcommon.uri.space import SpaceURI

    mappings, by_commit = read_catalogue_mappings(build_dir)
    current = SpaceURI.current_catalogues()
    if not mappings and not by_commit:
        if current is not None and (current.mappings or current.by_commit):
            SpaceURI.set_catalogues(current.without_mappings())
        return {}
    if current is None:
        current = CataloguePool([], CatalogueResolver(catalogue_settings()))
    SpaceURI.set_catalogues(
        current.without_mappings().with_mappings(mappings, by_commit)
    )
    return mappings


def record_resolved_mappings(build_dir: Path) -> bool:
    """Write the namespaces the thread's pool resolved, once per build.

    Called after the build was created, when its steps have resolved.  Does
    nothing when the build directory already holds a record (a restart keeps
    the first run's) or no namespace was resolved.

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
    resolved = pool.resolved_mappings() if pool is not None else {}
    if not resolved:
        return False
    path.write_text(yaml.safe_dump(resolved, sort_keys=True), encoding="utf-8")
    return True
