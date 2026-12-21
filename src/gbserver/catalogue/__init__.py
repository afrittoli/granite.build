#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Resolution of ``space://steps/...`` from pinned step catalogues.

A space.yaml may list ``catalogues:``; each entry pins a catalogue repo at a
release (version and commit), or, on a development server only, follows a
branch.  :class:`CataloguePool` serves the steps of those catalogues, after
:class:`CatalogueResolver` has fetched each pinned commit into the
:class:`CatalogueStore` and verified it.  A build may override where single
steps resolve from (``--with-step``, development server only), and a recipe's
``recipe.yaml`` may pin the steps it uses to releases of catalogues the space
lists, for that build only.
"""

from gbserver.catalogue.channel_pool import ChannelHit, ChannelPool
from gbserver.catalogue.config import CatalogueEntry, parse_catalogue_entries
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.mappings import (
    RESOLVED_MAPPINGS_FILE,
    drop_client_resolved_mappings,
    install_build_mappings,
    install_catalogue_mappings,
    install_recorded_mappings,
    record_resolved_mappings,
    write_resolved_mappings,
)
from gbserver.catalogue.overrides import (
    RESOLVED_COMMITS_FILE,
    archive_step_overrides,
    drop_client_resolved_commits,
    install_recorded_commits,
    install_step_overrides,
    override_entries,
    record_resolved_commits,
    refuse_unless_development_server,
    write_resolved_commits,
)
from gbserver.catalogue.pool import CatalogueHit, CataloguePool
from gbserver.catalogue.recipe import (
    RECIPE_FILE,
    Recipe,
    RecipePin,
    install_recipe,
    local_recipe_refusal,
    lock_file_name,
    lock_from_record,
    lock_record,
    parse_recipe,
    read_recipe,
    read_recipe_lock,
)
from gbserver.catalogue.resolver import (
    CatalogueRecord,
    CatalogueResolver,
    OpenCatalogue,
)
from gbserver.catalogue.settings import (
    catalogue_settings,
    override_catalogue_settings,
)
from gbserver.catalogue.store import SHARED_SCOPE, CatalogueStore, space_scope

__all__ = [
    "RECIPE_FILE",
    "RESOLVED_COMMITS_FILE",
    "RESOLVED_MAPPINGS_FILE",
    "Recipe",
    "RecipePin",
    "install_recipe",
    "local_recipe_refusal",
    "lock_file_name",
    "lock_from_record",
    "lock_record",
    "parse_recipe",
    "read_recipe",
    "read_recipe_lock",
    "install_build_mappings",
    "install_catalogue_mappings",
    "install_recorded_commits",
    "install_recorded_mappings",
    "record_resolved_commits",
    "record_resolved_mappings",
    "write_resolved_commits",
    "write_resolved_mappings",
    "CatalogueEntry",
    "CatalogueError",
    "CatalogueHit",
    "CataloguePool",
    "CatalogueRecord",
    "CatalogueResolver",
    "CatalogueStore",
    "ChannelHit",
    "ChannelPool",
    "OpenCatalogue",
    "SHARED_SCOPE",
    "archive_step_overrides",
    "drop_client_resolved_commits",
    "drop_client_resolved_mappings",
    "install_step_overrides",
    "override_entries",
    "refuse_unless_development_server",
    "catalogue_settings",
    "override_catalogue_settings",
    "parse_catalogue_entries",
    "space_scope",
]
