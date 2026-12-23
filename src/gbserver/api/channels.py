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
read-only endpoints relax that: the recipe lock endpoint may be called by a
member of the space, and the withdrawn-versions and step-lineage-builds
endpoints by any authenticated caller (both read only state derived from
the public signed indexes, and the latter filters its results by the
caller's space access like the build listing APIs).
"""

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import yaml
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from gbcommon.catalogue.lockfile import parse_ref
from gbserver.api.utils import (
    NO_ACCESSIBLE_SPACE,
    is_space_admin,
    is_super_admin,
    scope_space_name_filter,
)
from gbserver.catalogue.channel_cache import (
    WITHDRAWN,
    ChannelCache,
    ChannelCacheError,
    due,
)
from gbserver.catalogue.channel_pool import ChannelPool
from gbserver.catalogue.channels_config import (
    AcceptedChannel,
    SpaceChannel,
    accepted_channels_with_project,
    parse_space_channels,
)
from gbserver.catalogue.semver_range import parse as parse_range
from gbserver.spaces.db_space import channel_state_key, get_space_config_uri
from gbserver.spaces.local_secrets_isolation import load_space_config
from gbserver.spaces.user_spaces_list import space_access_check
from gbserver.storage.singleton_storage import get_admin_storage
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

channels_api = FastAPI()


@channels_api.exception_handler(ChannelCacheError)
def _cache_error(_request: Request, exc: ChannelCacheError) -> JSONResponse:
    """Report a channel state the server cannot read, with the file it is in."""
    logger.error("%s", exc)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": str(exc)},
    )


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


class ChannelWithdrawnResponse(BaseModel):
    """A channel's currently withdrawn step versions, with their reasons.

    ``withdrawn`` maps each step to its withdrawn versions, each carrying the
    recorded withdrawal reason ("" when none was).
    """

    channel: str
    withdrawn: Dict[str, Dict[str, str]]


class StepLineageBuild(BaseModel):
    """One build whose step lineage matched a step-lineage query.

    The build's identity fields come from its stored record; the channel,
    step, version and content_hash fields are the lineage record that matched
    (the first one found for the build), so the caller can see why the build
    is in the answer.
    """

    build_id: str
    name: str
    space_name: str
    status: str
    created_time: datetime
    channel: str
    step: str
    version: str
    content_hash: str


class StepLineageBuildsResponse(BaseModel):
    """The builds whose step lineage matched a step-lineage query."""

    builds: List[StepLineageBuild]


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


def _find_accepted(name: str) -> Optional[AcceptedChannel]:
    """The accepted channel called ``name``, None when the server accepts none."""
    for channel in accepted_channels_with_project():
        if channel.name == name:
            return channel
    return None


def _accepted(name: str) -> AcceptedChannel:
    """The accepted channel called ``name``; 404 when the server accepts none.

    The built-in project channel ``gb`` is accepted whether or not the
    deployment configures it, so refreshing, updating, approving, status
    and withdrawal all see the same channels as the space loader.
    """
    accepted = _find_accepted(name)
    if accepted is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No accepted channel '{name}'",
        )
    return accepted


def _space_subscriptions(space_name: str) -> List[SpaceChannel]:
    """The space's channel subscriptions, read with the build space loader.

    ``space.yaml`` is read the way a build reads it (``load_space_config``):
    a ``db://`` space is served from its stored snapshot, and a git space
    on a config branch is cloned at that branch.  A subscription to a
    channel the server does not accept is kept, with a warning, so the
    space's other channels stay usable; a step reference to it fails.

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
        config = load_space_config(get_space_config_uri(stored), row=stored)
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot read the channels of space '{space_name}' ({exc})",
        ) from exc
    try:
        return parse_space_channels(
            config.channels,
            accepted_channels_with_project(),
            allow_unaccepted=True,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc


def _state_key(space_name: str) -> str:
    """What the accepted indexes of a registered space are stored under."""
    stored = get_admin_storage().space_storage.get_by_name(space_name)
    return channel_state_key(stored) if stored is not None else space_name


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
        "versions": {step: dict(states) for step, states in result.versions.items()},
        "held": {step: dict(reasons) for step, reasons in result.held.items()},
        "skipped": {step: dict(why) for step, why in result.skipped.items()},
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


@channels_api.get("/{name}/withdrawn")
def channel_withdrawn(name: str, request: Request) -> ChannelWithdrawnResponse:
    """The channel's currently withdrawn step versions (read-only).

    The union of the versions the server's cache holds withdrawn (the
    admission state an admin's withdrawal or the gate set) and the versions
    the cached index itself lists as withdrawn — the same two places step
    resolution refuses a version at.  Each carries the recorded withdrawal
    reason, "" when none was.  Read-only and open to any authenticated
    caller: a channel index is a public signed document, and a withdrawn
    version is the one piece of its state a build's reader needs to judge a
    past build (``gb build lineage --show-withdrawn`` reads this).  Only the
    current cache state is reported; the stored lineage of past builds is
    never rewritten to match it.
    """
    _accepted(name)
    cache = ChannelCache.from_settings()
    reasons = cache.reasons(name)
    withdrawn: Dict[str, Dict[str, str]] = {}

    def _add(step: str, version: str) -> None:
        withdrawn.setdefault(step, {}).setdefault(
            version, reasons.get(f"{step}/{version}", "")
        )

    for step, states in cache.admission(name).items():
        for version, state in states.items():
            if state == WITHDRAWN:
                _add(step, version)
    index = cache.cached_index(name)
    if index is not None:
        for repository in index.repositories:
            for step, entry in repository.steps.items():
                for version in entry.withdrawn:
                    _add(step, version)
    return ChannelWithdrawnResponse(
        channel=name,
        withdrawn={
            step: dict(versions) for step, versions in sorted(withdrawn.items())
        },
    )


def _hash_key(value: str) -> str:
    """A content hash without its ``sha256:`` prefix, so both spellings match."""
    return value[len("sha256:") :] if value.startswith("sha256:") else value


def _step_lineage_record(step_run: Any) -> Optional[Dict[str, Any]]:
    """The channel lineage record a step run stored, None when it has none.

    A step resolved from a channel records its origin (see
    ``ChannelHit.lineage``) in ``StoredStepRun.metadata`` under the
    ``catalogue`` key, as a JSON string.  Anything else — no metadata, no
    ``catalogue`` key, a value that is not a JSON object — is not a channel
    lineage record and contributes nothing.
    """
    metadata = getattr(step_run, "metadata", None)
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get("catalogue")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _record_matches(
    record: Dict[str, Any],
    content_hash: str,
    channel: str,
    step: str,
    version: str,
) -> bool:
    """Whether a lineage record matches every filter that was given.

    The ``content_hash`` compares without its ``sha256:`` prefix, so both
    spellings of the same hash match; the other filters compare exactly.
    """
    if content_hash and _hash_key(str(record.get("content_hash") or "")) != _hash_key(
        content_hash
    ):
        return False
    for field, wanted in (("channel", channel), ("step", step), ("version", version)):
        if wanted and str(record.get(field) or "") != wanted:
            return False
    return True


@channels_api.get("/step-lineage/builds")
def find_builds_by_step_lineage(
    request: Request,
    content_hash: str = "",
    channel: str = "",
    step: str = "",
    version: str = "",
    space_name: str = "",
) -> StepLineageBuildsResponse:
    """Find builds whose step lineage matches the given filters.

    A channel step's stored lineage record (channel, step name, version,
    commit, content hash) is never modified after the build runs — a
    withdrawal changes the channel's state, not the past.  This endpoint
    answers the question a withdrawal raises: which builds used what is now
    withdrawn.  A record matches when it agrees with every filter given:
    ``content_hash`` anchors the query (the hash of the step tree a build
    verified, with or without its ``sha256:`` prefix), and ``channel``,
    ``step`` and ``version`` narrow it — or name the target outright, which
    is how ``gb channel withdraw`` finds the builds that used the withdrawn
    version.  At least one filter is required (422 otherwise).

    Read-only.  Scoped by the caller's space access like the build listing
    APIs (``scope_space_name_filter``): a caller sees a matching build only
    in a space they may list builds of, and ``space_name`` narrows further.
    A super admin sees every match.

    The step runs are scanned page by page (the lineage record rides the
    step run's JSON column, which no index serves), so this is a whole-store
    read: bounded memory, not a cheap lookup.  Each build appears once, with
    the first matching record found for it.
    """
    if not any((content_hash, channel, step, version)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "One of content_hash, channel, step or version is required to "
                "search builds by step lineage"
            ),
        )
    scoped_space_name = scope_space_name_filter(request, space_name)
    if scoped_space_name is NO_ACCESSIBLE_SPACE:
        return StepLineageBuildsResponse(builds=[])
    storage = get_admin_storage()
    matched: Dict[str, Dict[str, Any]] = {}
    for page in storage.step_storage.get_paged():
        for step_run in page:
            record = _step_lineage_record(step_run)
            if record is None or not _record_matches(
                record, content_hash, channel, step, version
            ):
                continue
            # A build with several matching steps reports the first record
            # found for it: once per build is the shape callers page over.
            matched.setdefault(getattr(step_run, "build_id", ""), record)
    if not matched:
        return StepLineageBuildsResponse(builds=[])
    builds = storage.build_storage.get_by_where({"uuid": sorted(matched)})
    allowed: Optional[List[str]] = None
    if isinstance(scoped_space_name, list):
        allowed = scoped_space_name
    elif scoped_space_name:
        allowed = [scoped_space_name]
    entries: List[StepLineageBuild] = []
    for build in builds:
        if allowed is not None and build.space_name not in allowed:
            continue
        record = matched[build.uuid]
        entries.append(
            StepLineageBuild(
                build_id=build.uuid,
                name=build.name,
                space_name=build.space_name,
                status=str(build.status.name),
                created_time=build.created_time,
                channel=str(record.get("channel") or ""),
                step=str(record.get("step") or ""),
                version=str(record.get("version") or ""),
                content_hash=str(record.get("content_hash") or ""),
            )
        )
    entries.sort(key=lambda entry: (entry.created_time, entry.build_id), reverse=True)
    return StepLineageBuildsResponse(builds=entries)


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
    subscriptions = _space_subscriptions(space_name)
    state_key = _state_key(space_name)
    if body.name:
        if not any(subscription.name == body.name for subscription in subscriptions):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"Space '{space_name}' subscribes to no channel " f"'{body.name}'"
                ),
            )
        updated = [_move_to_cached(cache, state_key, _accepted(body.name))]
        return SpaceUpdateResponse(space=space_name, channels=updated)
    # Compute every due channel before moving any: a bad schedule (or an
    # unaccepted one) must not leave the earlier channels already moved.
    now = datetime.now(timezone.utc)
    due_subscriptions = []
    for subscription in subscriptions:
        try:
            is_due = due(
                subscription,
                _last_update(cache, state_key, subscription.name),
                now,
            )
        except ChannelCacheError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
            ) from exc
        if is_due:
            due_subscriptions.append(subscription)
    moves: List[AcceptedChannel] = []
    for subscription in due_subscriptions:
        accepted = _find_accepted(subscription.name)
        if accepted is None:
            # A space may keep a subscription to a channel the server does
            # not accept; it has no index to move to, and must not block
            # the space's other channels.
            continue
        moves.append(accepted)
    updated = [_move_to_cached(cache, state_key, accepted) for accepted in moves]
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
        accepted_names={channel.name for channel in accepted_channels_with_project()},
        state_key=_state_key(space_name),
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
