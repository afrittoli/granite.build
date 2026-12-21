#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The admin REST API of the server's channel cache.

These endpoints drive :class:`gbserver.catalogue.channel_cache.ChannelCache`
for an administrator: refreshing an accepted channel, approving or
withdrawing one of its versions, reading its admission state, and moving a
space's subscriptions to the indexes the server already cached (a space
update never refreshes; the refresh endpoints need a super-admin).  They
sit next to the
catalogue resolution the server does at build time, and are admin-only the
same way the catalogue approval endpoints are: the channel endpoints need a
super-admin, the space one an admin of the space (or a super-admin).  The
recipe lock endpoint is read-only, so a member of the space may call it too.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

import yaml
from fastapi import FastAPI, HTTPException, Request, status
from pydantic import BaseModel

from gbcommon.catalogue.lockfile import parse_ref
from gbserver.api.utils import is_space_admin, is_super_admin
from gbserver.catalogue.channel_cache import ChannelCache, ChannelCacheError, due
from gbserver.catalogue.channel_pool import ChannelPool
from gbserver.catalogue.channels_config import (
    AcceptedChannel,
    SpaceChannel,
    accepted_channels,
    parse_space_channels,
)
from gbserver.catalogue.semver_range import parse as parse_range
from gbserver.catalogue.store import FetchError, fetch_git_files
from gbserver.spaces.db_space import get_space_config_uri
from gbserver.spaces.user_spaces_list import space_access_check
from gbserver.storage.singleton_storage import get_admin_storage

channels_api = FastAPI()

#: The most channel step references one recipe-lock request may resolve.
#: Each reference runs a full channel pool lookup, so an unbounded request
#: would turn one cheap authenticated call into unbounded server load.
MAX_RECIPE_LOCK_STEPS = 200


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


class RecipeLockRequest(BaseModel):
    """A recipe's channel step references, for lock resolution.

    Holds what ``gb recipe lock`` read out of the recipe's ``recipe.yaml``:
    its name (which names the lock file) and the ``steps:`` requirements,
    keyed by channel-qualified reference.
    """

    name: str
    steps: Dict[str, str]


class RecipeLockStep(BaseModel):
    """One resolved channel step reference, for a recipe's lock file."""

    version: str
    commit: str
    content_hash: str
    repository: str


class RecipeLockResponse(BaseModel):
    """The releases a recipe's channel step references resolved to."""

    space: str
    recipe: str
    steps: Dict[str, RecipeLockStep]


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


def _space_config_data(uri: str) -> Dict[str, Any]:
    """The parsed ``space.yaml`` a space's config URI names.

    A ``file://`` URI names the space's directory (or the file itself) on
    this server — the standalone space — so its ``space.yaml`` is read from
    disk.  Any other URI is a git repository, read at the tip of its
    default branch.

    Args:
        uri: The space's config URI, as ``get_space_config_uri`` returns it.

    Returns:
        The parsed document, {} when it is empty or not a mapping.

    Raises:
        FetchError: If a git-served space.yaml cannot be fetched.
        OSError: If a file-served space.yaml cannot be read.
        UnicodeDecodeError: If the bytes are not UTF-8.
        yaml.YAMLError: If the document does not parse.
    """
    if uri.startswith("file:"):
        path = Path(unquote(urlparse(uri).path))
        if path.is_dir():
            path = path / "space.yaml"
        text = path.read_text(encoding="utf-8")
    else:
        blob, = fetch_git_files(uri, ["space.yaml"])
        text = blob.decode("utf-8")
    data = yaml.safe_load(text)
    return data if isinstance(data, dict) else {}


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
        data = _space_config_data(get_space_config_uri(stored))
    except (FetchError, OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Cannot read the channels of space '{space_name}' "
                f"({exc}); name the channel to update explicitly"
            ),
        ) from exc
    try:
        return parse_space_channels(data.get("channels"), accepted_channels())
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


def _move_to_cached(
    cache: ChannelCache, space: str, accepted: AcceptedChannel
) -> SpaceChannelUpdate:
    """Move the space to the channel's cached index, without refreshing it.

    The update never refreshes: it only records an index commit a refresh
    (a super-admin's, or the schedule's) already fetched and verified, so a
    space admin cannot accelerate the deployment-wide gate.  A channel that
    was never refreshed is refused before the space's state is touched.
    """
    try:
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
        "held": {
            step: dict(reasons) for step, reasons in result.held.items()
        },
    }


@channels_api.post("/{name}/approve")
def approve_version(name: str, body: VersionRequest, request: Request) -> dict:
    """Approve a pending (or held) version of a channel's step (admin only).

    A held version is re-verified first; the approval refuses while its
    release record still does not verify.
    """
    _require_super_admin(request)
    accepted = _accepted(name)
    try:
        ChannelCache.from_settings().approve(accepted, body.step, body.version)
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
    """The channel's cached index commit and admission state (admin only).

    The response also says whether the deployment pinned a signer for the
    channel: a channel accepted without one (a development server only)
    reports ``signer_pinned: false``, which ``gb channel status`` shows as
    "signer not pinned".
    """
    _require_super_admin(request)
    accepted = _accepted(name)
    result = ChannelCache.from_settings().status(name)
    result["signer_pinned"] = bool(accepted.keys)
    return result


@channels_api.post("/space/{space_name}/update")
def update_space_channels(
    space_name: str, body: SpaceUpdateRequest, request: Request
) -> SpaceUpdateResponse:
    """Move a space's channel subscriptions to the server's cached indexes.

    With ``name``, only that channel — one the space's space.yaml
    subscribes to, so a space never holds subscription state for a channel
    it does not subscribe to; without it, every subscribed channel whose
    schedule is due.  No channel is refreshed here: the update only records
    an index commit a refresh (a super-admin's, or the schedule's) already
    fetched and verified, so a space admin cannot trigger the
    deployment-wide gate.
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
        updated = [_move_to_cached(cache, space_name, _accepted(body.name))]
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
            _move_to_cached(cache, space_name, _accepted(subscription.name))
        )
    return SpaceUpdateResponse(space=space_name, channels=updated)


def _require_space_member_or_admin(request: Request, space_name: str) -> None:
    """Refuse anyone but a member or an admin of the space (or a super-admin).

    The recipe lock endpoint is read-only, so a member of the space may use
    it, not only an admin.

    Raises HTTPException with 404 when the space does not exist, 401 when
    the caller is neither a member nor an admin of it.
    """
    storage = get_admin_storage()
    if storage.space_storage.get_by_name(space_name) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Space '{space_name}' not found",
        )
    if is_space_admin(request, space_name) or is_super_admin(request):
        return
    email = request.state.data["user"].email
    if not space_access_check(email, space_name):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                f"Membership of space '{space_name}' is required to resolve "
                "a recipe's lock"
            ),
        )


@channels_api.post("/space/{space_name}/recipe-lock")
def resolve_recipe_lock(
    space_name: str, body: RecipeLockRequest, request: Request
) -> RecipeLockResponse:
    """Resolve every channel step a recipe uses, for its lock file.

    Each reference of the recipe's ``steps:`` requirements resolves through
    the space's channel pool, at the versions the space accepted, narrowed
    by the requirement the recipe states for it.  At most
    ``MAX_RECIPE_LOCK_STEPS`` references are resolved per call.  Read-only:
    nothing the endpoint reads — the space's subscriptions, the cached
    indexes — is changed.  A member or an admin of the space (or a
    super-admin) may call it; ``gb recipe lock`` writes the lock file it
    returns.
    """
    _require_space_member_or_admin(request, space_name)
    if len(body.steps) > MAX_RECIPE_LOCK_STEPS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"A recipe may name at most {MAX_RECIPE_LOCK_STEPS} channel "
                f"steps; the request names {len(body.steps)}"
            ),
        )
    pool = ChannelPool(
        space_name,
        _space_subscriptions(space_name),
        ChannelCache.from_settings(),
    )
    steps: Dict[str, RecipeLockStep] = {}
    for ref in sorted(body.steps):
        requirement = body.steps[ref]
        try:
            channel, step, major = parse_ref(ref, f"recipe {body.name}")
            if requirement:
                parse_range(requirement)
            hit = pool.lookup(channel, step, major, requirement)
        except ValueError as exc:
            # LockError and CatalogueError are ValueErrors; either names
            # the reference or channel it refused.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        steps[ref] = RecipeLockStep(
            version=hit.version,
            commit=hit.commit,
            content_hash=hit.content_hash,
            repository=hit.repository,
        )
    return RecipeLockResponse(space=space_name, recipe=body.name, steps=steps)
