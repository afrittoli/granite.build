#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Resolution of ``space://steps/...`` from pinned step catalogues.

A space.yaml may list ``catalogues:``; each entry pins a catalogue repo at a
release (version and commit).  :class:`CataloguePool` serves the steps of those
catalogues, after :class:`CatalogueResolver` has fetched each pinned commit
into the :class:`CatalogueStore` and verified it.
"""

from gbserver.catalogue.config import CatalogueEntry, parse_catalogue_entries
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.pool import CatalogueHit, CataloguePool
from gbserver.catalogue.resolver import CatalogueResolver, OpenCatalogue
from gbserver.catalogue.settings import (
    catalogue_settings,
    override_catalogue_settings,
)
from gbserver.catalogue.store import CatalogueStore, SHARED_SCOPE, space_scope

__all__ = [
    "CatalogueEntry",
    "CatalogueError",
    "CatalogueHit",
    "CataloguePool",
    "CatalogueResolver",
    "CatalogueStore",
    "OpenCatalogue",
    "SHARED_SCOPE",
    "catalogue_settings",
    "override_catalogue_settings",
    "parse_catalogue_entries",
    "space_scope",
]
