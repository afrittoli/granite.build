#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A build's ``--with-step`` overrides and recorded branch commits.

The CLI writes the overrides into the build archive as
:data:`~gbcommon.catalogue.overrides.STEP_OVERRIDES_FILE`.  When a build is
created from its directory, :func:`install_step_overrides` reads that file and
adds the overrides to the catalogue pool step resolution uses.  Only a
development server accepts the file; any other server refuses the build.

The first run of a build records the commit each branch pin and ``@<branch>``
override resolved to in server-side storage, on the stored build itself
(``StoredBuild.resolved_commits``, produced by :func:`record_resolved_commits`);
a restart reads that record back (:func:`install_recorded_commits`) and serves
those commits, so every run of one build sees the same trees.  The record is
written once, on the first run that follows a branch, and never overwritten.
The :data:`RESOLVED_COMMITS_FILE` the build output holds is a display copy of
the record only: nothing reads it back, and every extraction of a build archive
drops it (:func:`drop_client_resolved_commits`), so a client-supplied copy is
never trusted.
"""

import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import yaml

from gbcommon.catalogue.overrides import (
    STEP_OVERRIDES_FILE,
    StepOverride,
    StepOverrideError,
    check_unique,
    load_step_overrides,
)
from gbserver.catalogue.config import CatalogueEntry
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.pool import CataloguePool
from gbserver.catalogue.resolver import CatalogueResolver
from gbserver.catalogue.settings import catalogue_settings
from gbserver.types.deployment import GBServerDeploymentSettings
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: The display copy, in the build output, of the commits the build's branch
#: pins and ``@<branch>`` overrides resolved to on its first run.  The record
#: itself lives in server-side storage (``StoredBuild.resolved_commits``):
#: nothing reads this file back, and every extraction of a build archive
#: drops it, so a client-supplied copy is never trusted.
RESOLVED_COMMITS_FILE = "gb-resolved-commits.yaml"


def override_name(step: str) -> str:
    """The catalogue name of the override of ``step``, used in messages and lineage."""
    return "override-" + step.replace("/", "-").replace("_", "-")


def override_entries(overrides: Sequence[StepOverride]) -> Dict[str, CatalogueEntry]:
    """Step name to the catalogue entry its override pins.

    A ``file://`` override is a live working tree; a ``git+...@<branch>`` one a
    branch pin; a ``git+...@<commit>`` one a commit pinned without a version.

    Raises:
        CatalogueError: If an override is malformed or a step is overridden
            twice.
    """
    try:
        check_unique(overrides)
    except StepOverrideError as exc:
        raise CatalogueError("with-step", str(exc)) from exc
    entries: Dict[str, CatalogueEntry] = {}
    for override in overrides:
        name = override_name(override.step)
        try:
            uri, branch, commit = override.split()
            entries[override.step] = CatalogueEntry(
                name=name, uri=uri, branch=branch, commit=commit
            )
        except (StepOverrideError, ValueError) as exc:
            raise CatalogueError(name, str(exc)) from exc
    return entries


def refuse_unless_development_server(
    overrides: Sequence[StepOverride],
    settings: Optional[GBServerDeploymentSettings] = None,
) -> None:
    """Refuse step overrides on a server that is not a development server.

    Raises:
        CatalogueError: Naming the first override's catalogue and the reason.
    """
    settings = settings or catalogue_settings()
    if overrides and not settings.development_server:
        first = overrides[0]
        raise CatalogueError(
            override_name(first.step),
            f"--with-step {first.step}={first.uri}: step overrides are accepted "
            "only by a development server; they serve unreleased, unsigned "
            "steps",
        )


def read_step_overrides(build_dir: Path) -> List[StepOverride]:
    """The overrides in ``build_dir``, or an empty list when it has none.

    Raises:
        CatalogueError: If the overrides file is malformed.
    """
    path = Path(build_dir) / STEP_OVERRIDES_FILE
    if not path.is_file():
        return []
    try:
        return load_step_overrides(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, StepOverrideError) as exc:
        raise CatalogueError("with-step", str(exc)) from exc


def archive_step_overrides(archive_bytes: bytes) -> List[StepOverride]:
    """The overrides in a zip build archive, or an empty list.

    An archive that is not a zip (a tar, or unreadable bytes) yields an empty
    list here; the build directory is checked again when the build is made
    (:func:`install_step_overrides`).

    Raises:
        CatalogueError: If the overrides file is malformed.
    """
    try:
        with zipfile.ZipFile(BytesIO(archive_bytes)) as archive:
            try:
                data = archive.read(STEP_OVERRIDES_FILE)
            except KeyError:
                return []
    except zipfile.BadZipFile:
        return []
    try:
        return load_step_overrides(data.decode("utf-8"))
    except (UnicodeDecodeError, StepOverrideError) as exc:
        raise CatalogueError("with-step", str(exc)) from exc


def install_step_overrides(build_dir: Path) -> List[StepOverride]:
    """Read the build's overrides and add them to step resolution.

    The overrides are added to the catalogue pool of the space in force on
    this thread (``SpaceURI``), or to a pool of their own when the space pins
    no catalogue.  A build without overrides removes any a previous build on
    the thread left.

    Args:
        build_dir: The build's directory.

    Returns:
        The overrides installed.

    Raises:
        CatalogueError: If the file is malformed, or the server is not a
            development server.
    """
    from gbcommon.uri.space import SpaceURI

    overrides = read_step_overrides(build_dir)
    current: Optional[CataloguePool] = SpaceURI.current_catalogues()
    if not overrides:
        if current is not None and current.overrides:
            SpaceURI.set_catalogues(current.without_overrides())
        return []
    settings = catalogue_settings()
    refuse_unless_development_server(overrides, settings)
    entries = override_entries(overrides)
    if current is None:
        current = CataloguePool([], CatalogueResolver(settings))
    SpaceURI.set_catalogues(current.without_overrides().with_overrides(entries))
    return overrides


def install_recorded_commits(recorded: Dict[str, Any]) -> Dict[str, Any]:
    """Serve the branch commits an earlier run of this build recorded.

    Replaces the thread's catalogue pool with one that opens each recorded
    branch pin and ``@<branch>`` override at its recorded commit, and re-runs
    the record phase: unchanged entries reuse the records already read, while
    a pin whose commit changed is verified again.  The record comes from
    server-side storage (``StoredBuild.resolved_commits``), which the runner
    passes explicitly — never from a file in the client-controlled build
    archive.  Nothing changes when there is no record (a first run).

    Args:
        recorded: The server-side record, ``{"catalogues": {key: pin},
            "overrides": {step: pin}}`` as :func:`record_resolved_commits`
            produced it.

    Returns:
        The record that was applied (empty when there was none).
    """
    from gbcommon.uri.space import SpaceURI

    if not recorded:
        return {}
    current: Optional[CataloguePool] = SpaceURI.current_catalogues()
    if current is not None:
        SpaceURI.set_catalogues(current.with_recorded_commits(recorded))
        logger.info("serving the branch commits recorded by an earlier run")
    return recorded


def record_resolved_commits(pool: CataloguePool) -> Dict[str, Dict[str, Dict[str, str]]]:
    """Return the commits the pool's branch pins and overrides resolved to.

    Returns:
        ``{"catalogues": {key: pin}, "overrides": {step: pin}}``, each pin
        ``{uri, branch, commit}``; empty while no branch was followed.
    """
    return pool.resolved_commits()


def write_resolved_commits(build_dir: Path) -> bool:
    """Write the commits the thread's pool resolved branches to, replacing any record.

    Called after the build was created, when its steps have resolved.  The
    file is the build output's display copy of the server-side record
    (``StoredBuild.resolved_commits``): nothing reads it back — every
    extraction of a build archive drops it (see
    :func:`drop_client_resolved_commits`) — it only shows users what the
    build's branches resolved to.  Does nothing when no branch was followed.

    Args:
        build_dir: The build's directory, as extracted from its archive.

    Returns:
        Whether a record was written; the caller then stores the directory
        back as the build's archive.
    """
    from gbcommon.uri.space import SpaceURI

    pool: Optional[CataloguePool] = SpaceURI.current_catalogues()
    resolved = record_resolved_commits(pool) if pool is not None else {}
    if not resolved:
        return False
    text = yaml.safe_dump(resolved, sort_keys=True)
    path = Path(build_dir) / RESOLVED_COMMITS_FILE
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def drop_client_resolved_commits(build_dir: Path) -> bool:
    """Remove a client-supplied resolved-commits record from ``build_dir``.

    The record of what a build's branches resolved to is the server's own
    and lives in server-side storage (``StoredBuild.resolved_commits``);
    the :data:`RESOLVED_COMMITS_FILE` inside a build archive is a display
    copy only, so one a client put there is never trusted.  Every site that
    extracts a build archive calls this — first runs and restarts alike —
    so nothing ever reads a record back from a build directory.

    Args:
        build_dir: The build's directory, as extracted from its archive.

    Returns:
        Whether a record was removed.
    """
    path = Path(build_dir) / RESOLVED_COMMITS_FILE
    if not path.is_file():
        return False
    logger.info(
        "removing the %s display copy from the extracted build directory; "
        "the record itself lives in server-side storage",
        RESOLVED_COMMITS_FILE,
    )
    path.unlink()
    return True
