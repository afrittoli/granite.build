#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The admin REST API of the server's channel cache.

These endpoints drive :class:`gbserver.catalogue.channel_cache.ChannelCache`
for an administrator: refreshing an accepted channel, approving or
withdrawing one of its versions, reading its admission state, and moving a
space's subscriptions to the freshly cached indexes.  They sit next to the
catalogue resolution the server does at build time, and are admin-only the
same way the catalogue approval endpoints are: the channel endpoints need a
super-admin, the space one an admin of the space (or a super-admin).
"""

from datetime import datetime, timezone
from typing import List, Optional

import yaml
from fastapi import FastAPI, HTTPException, Request, status
from pydantic import BaseModel

from gbserver.api.utils import is_space_admin, is_super_admin
from gbserver.catalogue.channel_cache import ChannelCache, ChannelCacheError, due
from gbserver.catalogue.channels_config import (
    AcceptedChannel,
    SpaceChannel,
    accepted_channels,
    parse_space_channels,
)
from gbserver.catalogue.store import FetchError, fetch_git_files
from gbserver.spaces.db_space import get_space_config_uri
from gbserver.storage.singleton_storage import get_admin_storage

channels_api = FastAPI()


class VersionRequest(BaseModel):
    """A step version of a channel, named for an approval or withdrawal."""

    step: str
    version: str


class WithdrawRequest(VersionRequest):
    """A withdrawal of a step version, with its reason."""

    reason: str


class SpaceUpdateRequest(BaseModel):
    """A space channel update: every due subscription, or just ``name``."""

    name: Optional[str] = None


class SpaceChannelUpdate(BaseModel):
    """One channel of a space, moved to a freshly cached index."""

    name: str
    accepted_index_commit: str


class SpaceUpdateResponse(BaseModel):
    """The channels a space channel update moved."""

    space: str
    channels: List[SpaceChannelUpdate]


def _require_super_admin(request: Request) -> None:
    """Refuse anything but a super-admin (the channel admin endpoints)."""
    if not is_super_admin(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin access required to administer channels",
        )


def _require_space_admin(request: Request, space_name: str) -> None:
    """Refuse anyone but an admin of the space (or a super-admin).

    Raises HTTPException with 404 when the space does not exist, 401 when
    the caller may not administer it.
    """
    storage = get_admin_storage()
    space = storage.space_storage.get_by_name(space_name)
    if space is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Space '{space_name}' not found",
        )
    if not (is_space_admin(request, space_name) or is_super_admin(request)):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin access required to update a space's channels",
        )


def _accepted(name: str) -> AcceptedChannel:
    """The accepted channel called ``name``; 404 when the server accepts none."""
    for channel in accepted_channels():
        if channel.name == name:
            return channel
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"No accepted channel '{name}'",
    )


def _space_subscriptions(space_name: str) -> List[SpaceChannel]:
    """The space's channel subscriptions, read from its space.yaml.

    Raises HTTPException with 404 when the space does not exist, 400 when
    its configuration cannot be read or lists an invalid subscription.
    """
    storage = get_admin_storage()
    stored = storage.space_storage.get_by_name(space_name)
    if stored is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Space '{space_name}' not found",
        )
    try:
        blob, = fetch_git_files(get_space_config_uri(stored), ["space.yaml"])
        data = yaml.safe_load(blob.decode("utf-8")) or {}
    except (FetchError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Cannot read the channels of space '{space_name}' "
                f"({exc}); name the channel to update explicitly"
            ),
        ) from exc
    try:
        return parse_space_channels(
            data.get("channels") if isinstance(data, dict) else None,
            accepted_channels(),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


def _last_update(cache: ChannelCache, space: str, channel: str) -> Optional[datetime]:
    """When the space last accepted an index of the channel (None: never).

    A stamp without a timezone is read as UTC, so it always compares with
    the aware ``now`` the endpoint passes on.
    """
    stamp = cache.space_state(space, channel)["updated_at"]
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _refresh_and_update(
    cache: ChannelCache, space: str, accepted: AcceptedChannel
) -> SpaceChannelUpdate:
    """Refresh the channel, then move the space to the cached index.

    A failed refresh raises before the space's accepted commit is touched.
    """
    try:
        cache.refresh(accepted)
        commit = cache.update_space(space, accepted.name)
    except ChannelCacheError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return SpaceChannelUpdate(name=accepted.name, accepted_index_commit=commit)


@channels_api.post("/{name}/refresh")
def refresh_channel(name: str, request: Request) -> dict:
    """Refresh an accepted channel's cache (admin only)."""
    _require_super_admin(request)
    accepted = _accepted(name)
    try:
        result = ChannelCache.from_settings().refresh(accepted)
    except ChannelCacheError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return {
        "channel": result.channel,
        "index_commit": result.index_commit,
        "previous_commit": result.previous_commit,
        "versions": {
            step: dict(states) for step, states in result.versions.items()
        },
    }


@channels_api.post("/{name}/approve")
def approve_version(name: str, body: VersionRequest, request: Request) -> dict:
    """Approve a pending version of a channel's step (admin only)."""
    _require_super_admin(request)
    _accepted(name)
    try:
        ChannelCache.from_settings().approve(name, body.step, body.version)
    except ChannelCacheError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return {"channel": name, "step": body.step, "version": body.version}


@channels_api.post("/{name}/withdraw")
def withdraw_version(name: str, body: WithdrawRequest, request: Request) -> dict:
    """Withdraw a version of a channel's step, with a reason (admin only)."""
    _require_super_admin(request)
    _accepted(name)
    try:
        ChannelCache.from_settings().withdraw(
            name, body.step, body.version, body.reason
        )
    except ChannelCacheError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return {
        "channel": name,
        "step": body.step,
        "version": body.version,
        "reason": body.reason,
    }


@channels_api.get("/{name}/status")
def channel_status(name: str, request: Request) -> dict:
    """The channel's cached index commit and admission state (admin only)."""
    _require_super_admin(request)
    _accepted(name)
    return ChannelCache.from_settings().status(name)


@channels_api.post("/space/{space_name}/update")
def update_space_channels(
    space_name: str, body: SpaceUpdateRequest, request: Request
) -> SpaceUpdateResponse:
    """Move a space's channel subscriptions to freshly cached indexes.

    With ``name``, only that channel — one the space's space.yaml
    subscribes to, so a space never holds subscription state for a channel
    it does not subscribe to; without it, every subscribed channel whose
    schedule is due.  Each channel is refreshed first: a space only moves
    to an index the refresh verified.
    """
    _require_space_admin(request, space_name)
    cache = ChannelCache.from_settings()
    if body.name:
        subscriptions = _space_subscriptions(space_name)
        if not any(subscription.name == body.name for subscription in subscriptions):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"Space '{space_name}' subscribes to no channel "
                    f"'{body.name}'"
                ),
            )
        updated = [_refresh_and_update(cache, space_name, _accepted(body.name))]
        return SpaceUpdateResponse(space=space_name, channels=updated)
    updated = []
    for subscription in _space_subscriptions(space_name):
        try:
            is_due = due(
                subscription,
                _last_update(cache, space_name, subscription.name),
                datetime.now(timezone.utc),
            )
        except ChannelCacheError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        if not is_due:
            continue
        updated.append(
            _refresh_and_update(cache, space_name, _accepted(subscription.name))
        )
    return SpaceUpdateResponse(space=space_name, channels=updated)
