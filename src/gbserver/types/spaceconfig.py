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
    channels: Optional[List[Dict[str, Any]]] = Field(default=None)
    """The channels the space subscribes to, served from the server's channel
    cache at the index commits the space accepted; each is
    ``{name, priority, schedule, narrow}`` (see
    ``gbserver.catalogue.channels_config.parse_space_channels``)."""
