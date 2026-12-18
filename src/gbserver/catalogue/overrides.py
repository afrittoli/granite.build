#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A build's ``--with-step`` overrides, read from its build directory.

The CLI writes the overrides into the build archive as
:data:`~gbcommon.catalogue.overrides.STEP_OVERRIDES_FILE`.  When a build is
created from its directory, :func:`install_step_overrides` reads that file and
adds the overrides to the catalogue pool step resolution uses.  Only a
development server accepts the file; any other server refuses the build.
"""

import zipfile
from io import BytesIO
from pathlib import Path
from typing import Dict, List, Optional, Sequence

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
