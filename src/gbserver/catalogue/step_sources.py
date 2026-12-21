#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The ``step_sources`` policy: where a build's steps may come from.

The server (deployment) setting is ``step_sources``: ``channels-only`` or
``any``.  Under ``channels-only`` a step URI must be a channel reference
(``space://steps/<channel>:<step>@<major>``, the default ``gb`` channel
included) or a builtin step; anything else — the space's own steps, a
``file://`` path, a direct git URI — is refused at build validation, with
an error naming the URI and the policy (see
:func:`gbserver.types.buildconfig.step_sources_refusal`).

The default follows the deployment: ``any`` on a development, standalone
or local deployment, ``channels-only`` otherwise.  A space may narrow the
policy to ``channels-only`` with a ``step_sources:`` setting in its
space.yaml; a space setting ``any`` under a ``channels-only`` system is
refused at space load (:func:`space_step_sources`).
"""

from typing import Optional

from gbcommon.uri.space import SpaceURI
from gbserver.catalogue.settings import catalogue_settings
from gbserver.types.deployment import MODE_STANDALONE

#: No restriction beyond the other settings.
ANY = "any"
#: Only channel references and builtin steps.
CHANNELS_ONLY = "channels-only"

#: The values the setting (system or space) may take.
VALUES = (CHANNELS_ONLY, ANY)

#: Deployment names (upper-cased, as the deprecated ``GB_ENVIRONMENT``
#: spelled them) that name a development deployment, whatever the mode.
_DEVELOPMENT_NAMES = frozenset({"DEV", "DEVELOPMENT", "LOCAL"})


def _is_development(settings) -> bool:
    """Whether ``settings`` describe a development, standalone or local deployment.

    A standalone server runs on the user's own machine (the legacy
    ``LOCAL`` name maps to standalone), and a shared server whose
    deployment name is a development one (the legacy ``DEV`` /
    ``DEVELOPMENT`` names, kept as the ``deployment_name``) is a
    development server too.

    Args:
        settings: The deployment settings.

    Returns:
        True when the deployment is a development, standalone or local one.
    """
    if settings.mode == MODE_STANDALONE:
        return True
    return str(settings.deployment_name or "").strip().upper() in _DEVELOPMENT_NAMES


def is_development_deployment(settings=None) -> bool:
    """Whether the deployment in force (or ``settings``) is a development one.

    A development, standalone or local deployment (see :func:`_is_development`
    for what counts).  Other catalogue code reads this to relax a production
    rule for development servers only — a channel accepted without a pinned
    signer, say — so the relaxation follows the deployment, not a second
    setting.

    Args:
        settings: The deployment settings to read; None (the default) reads
            the settings in force through
            :func:`gbserver.catalogue.settings.catalogue_settings`.

    Returns:
        True when the deployment is a development, standalone or local one.
    """
    return _is_development(settings if settings is not None else catalogue_settings())


def system_step_sources() -> str:
    """The system policy: the ``step_sources`` setting, or the deployment's default.

    Returns:
        :data:`ANY` or :data:`CHANNELS_ONLY`.  The setting wins when set;
        otherwise the default is ``any`` on a development, standalone or
        local deployment (:func:`is_development_deployment`) and
        ``channels-only`` otherwise.
    """
    settings = catalogue_settings()
    if settings.step_sources:
        return settings.step_sources
    return ANY if is_development_deployment(settings) else CHANNELS_ONLY


def space_step_sources(raw: Optional[str]) -> str:
    """Validate a space.yaml ``step_sources:`` setting against the system policy.

    A space may narrow the system policy to ``channels-only``, or leave
    the setting out to inherit it; a space setting ``any`` under a
    ``channels-only`` system is refused, or the space would widen what
    the deployment turned off.

    Args:
        raw: The setting as loaded from the space.yaml (None when absent).

    Returns:
        The effective policy for the space.

    Raises:
        ValueError: If ``raw`` is not one of :data:`VALUES`, or widens a
            ``channels-only`` system.
    """
    system = system_step_sources()
    if raw is None:
        return system
    if raw not in VALUES:
        raise ValueError(
            f"step_sources must be one of {list(VALUES)}, got {raw!r}"
        )
    if raw == ANY and system == CHANNELS_ONLY:
        raise ValueError(
            f"step_sources: {ANY!r} widens this server's step_sources policy "
            f"({CHANNELS_ONLY}); a space may only narrow it, by setting "
            f"step_sources: {CHANNELS_ONLY}"
        )
    return raw


def set_space_step_sources(policy: Optional[str]) -> None:
    """Set the space's ``step_sources`` override for this thread, or clear it.

    The override lives on :class:`~gbcommon.uri.space.SpaceURI`'s
    thread-local, cleared with the space's other channel state
    (``SpaceURI.set_baseuris``), so it cannot outlive the space that set
    it on a reused server thread.

    Args:
        policy: The policy the space narrowed to (e.g.
            ``channels-only``), or None to inherit the system policy.
            The value is not re-validated here; :func:`space_step_sources`
            decides it.
    """
    SpaceURI.set_step_sources(policy)


def current_step_sources() -> str:
    """The policy in force: the space's override, else the system policy.

    Returns:
        :data:`ANY` or :data:`CHANNELS_ONLY`.
    """
    override = SpaceURI.current_step_sources()
    return override if override in VALUES else system_step_sources()


__all__ = [
    "ANY",
    "CHANNELS_ONLY",
    "VALUES",
    "current_step_sources",
    "set_space_step_sources",
    "space_step_sources",
    "system_step_sources",
]
