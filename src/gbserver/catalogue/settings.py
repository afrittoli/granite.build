#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The server settings catalogue resolution reads."""

from contextlib import contextmanager
from typing import Iterator, Optional

from gbserver.types.deployment import GBServerDeploymentSettings

_override: Optional[GBServerDeploymentSettings] = None


def catalogue_settings() -> GBServerDeploymentSettings:
    """The deployment settings in force (the server's, unless overridden)."""
    if _override is not None:
        return _override
    from gbserver.types.constants import DEPLOYMENT_SETTINGS

    return DEPLOYMENT_SETTINGS


@contextmanager
def override_catalogue_settings(
    settings: GBServerDeploymentSettings,
) -> Iterator[None]:
    """Use ``settings`` instead of the server's, for the block (tests)."""
    global _override
    previous = _override
    _override = settings
    try:
        yield
    finally:
        _override = previous
