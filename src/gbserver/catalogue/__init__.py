#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Resolution of ``space://steps/<channel>:<step>`` through channels.

A space.yaml may list ``channels:``; each entry subscribes the space to a
channel the deployment accepts, served from the server's
:class:`ChannelCache` at the index commits the space accepted.  A build's
recipe (``recipe.yaml``) may state version ranges for the channel-qualified
references it uses and carry a lock file that pins them exactly, for that
build only.
"""

from gbserver.catalogue.channel_pool import ChannelHit, ChannelPool
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.recipe import (
    RECIPE_FILE,
    Recipe,
    check_recipe_lock,
    install_recipe,
    local_recipe_refusal,
    lock_file_name,
    lock_from_record,
    lock_record,
    parse_recipe,
    read_recipe,
    read_recipe_lock,
)
from gbserver.catalogue.settings import (
    catalogue_settings,
    override_catalogue_settings,
)

__all__ = [
    "RECIPE_FILE",
    "Recipe",
    "check_recipe_lock",
    "install_recipe",
    "local_recipe_refusal",
    "lock_file_name",
    "lock_from_record",
    "lock_record",
    "parse_recipe",
    "read_recipe",
    "read_recipe_lock",
    "CatalogueError",
    "ChannelHit",
    "ChannelPool",
    "catalogue_settings",
    "override_catalogue_settings",
]
