#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

from typing import Any, Dict, List, Optional

from pydantic import Field

from gbserver.types.config import Config


class SpaceSecretManagerConfig(Config):
    type: str
    config: dict


class SpaceConfig(Config):
    name: str = ""
    secret_manager: SpaceSecretManagerConfig
    base_uris: Optional[List[str]] = Field(default=None)
    variables: Optional[Dict[str, str]] = Field(default=None)
    catalogues: Optional[List[Dict[str, Any]]] = Field(default=None)
    """Pinned step catalogues, searched in order before ``base_uris``; each is
    ``{name, uri, version, commit, catalogue, source}`` (see
    ``gbserver.catalogue``)."""
    catalogue_mappings: Optional[Dict[str, str]] = Field(default=None)
    """The space's saved catalogue namespace mappings, ``{namespace: key or
    source uri}``, consulted when a reference's namespace names more than one
    of the space's catalogues; changed by ``gb catalogue map``."""
    catalogue_mappings_locked: bool = False
    """Refuse a build's ``--catalogue`` mapping that differs from this space's
    ``catalogue_mappings:`` default for the same namespace."""
    channels: Optional[List[Dict[str, Any]]] = Field(default=None)
    """The channels the space subscribes to, served from the server's channel
    cache at the index commits the space accepted; each is
    ``{name, priority, schedule, narrow}`` (see
    ``gbserver.catalogue.channels_config.parse_space_channels``)."""
