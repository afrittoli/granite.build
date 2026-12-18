#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The ``catalogues:`` list of a space.yaml."""

import re
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, field_validator

from gbcommon.catalogue.overrides import is_valid_branch
from gbserver.catalogue.errors import CatalogueError

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_CREDENTIAL_RE = re.compile(r"[A-Z_][A-Z0-9_]*")


class CatalogueEntry(BaseModel):
    """One pinned catalogue of a space, or a development pin.

    A release pin gives ``version`` and ``commit``.  A development pin, which
    only a development server accepts, gives ``branch`` (the server serves
    the branch head, resolved once per build), or ``commit`` without
    ``version`` (a ``--with-step`` override); neither is verified.

    Attributes:
        name: The local name, used in messages and lineage.
        uri: ``file:///abs/path`` (development server only), ``git+https://...``,
            ``git+ssh://...`` or ``git+file:///abs/path/to/bare.git``.
        version: The pinned release version, ``x.y.z``.  Ignored for ``file://``.
        commit: The pinned release commit, 40 lowercase hex.  Ignored for
            ``file://``.
        credential: The name of a space secret holding the git token of a
            private catalogue, an env-var-like name (``ACME_TOKEN``).  Empty
            for a public catalogue.  Ignored for ``file://``.
        branch: A branch of a git catalogue to follow (development pin);
            empty for a release pin.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    uri: str
    version: str = ""
    commit: str = ""
    credential: str = ""
    branch: str = ""

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        if not _NAME_RE.fullmatch(value):
            raise ValueError(f"invalid catalogue name {value!r}")
        return value

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: str) -> str:
        if value and not _VERSION_RE.fullmatch(value):
            raise ValueError(f"version must be x.y.z, got {value!r}")
        return value

    @field_validator("commit")
    @classmethod
    def _check_commit(cls, value: str) -> str:
        if value and not _COMMIT_RE.fullmatch(value):
            raise ValueError("commit must be 40 lowercase hex characters")
        return value

    @field_validator("credential")
    @classmethod
    def _check_credential(cls, value: str) -> str:
        if value and not _CREDENTIAL_RE.fullmatch(value):
            raise ValueError(
                f"credential must be an env-var-like name ([A-Z_][A-Z0-9_]*), "
                f"got {value!r}"
            )
        return value

    @field_validator("branch")
    @classmethod
    def _check_branch(cls, value: str) -> str:
        if value and not is_valid_branch(value):
            raise ValueError(f"invalid branch name {value!r}")
        return value

    @property
    def is_development_pin(self) -> bool:
        """Whether this git pin is served unverified (a branch, or a bare commit)."""
        return not self.is_file and (bool(self.branch) or not self.version)

    @property
    def is_file(self) -> bool:
        """Whether this is a ``file://`` (development, live) catalogue."""
        return self.uri.startswith("file:")

    @property
    def is_private(self) -> bool:
        """Whether this catalogue is fetched with the space's own credential."""
        return not self.is_file and bool(self.credential)


def parse_catalogue_entries(
    raw: Optional[List[Any]], development_server: Optional[bool] = None
) -> List[CatalogueEntry]:
    """Validate a space.yaml ``catalogues:`` list.

    A git catalogue must pin both ``version`` and ``commit``, or give only
    ``branch``; names must be unique.

    Args:
        raw: The list as loaded from YAML (None when absent).
        development_server: Whether the server reading the list is a
            development server; a branch pin is refused when False.  None
            (the CLI, which knows no server) does not check.

    Returns:
        The entries, in order.

    Raises:
        CatalogueError: If an entry is malformed.
    """
    entries: List[CatalogueEntry] = []
    seen = set()
    for index, item in enumerate(raw or []):
        label = item.get("name", f"#{index}") if isinstance(item, dict) else f"#{index}"
        try:
            entry = CatalogueEntry.model_validate(item)
        except ValueError as exc:
            raise CatalogueError(
                str(label), f"invalid catalogues entry: {exc}"
            ) from exc
        if entry.branch:
            if entry.is_file:
                raise CatalogueError(
                    entry.name, "branch applies to git catalogues only"
                )
            if entry.version or entry.commit:
                raise CatalogueError(
                    entry.name,
                    "give either branch, or version and commit, not both",
                    entry.version,
                    entry.commit,
                )
            if development_server is False:
                raise CatalogueError(
                    entry.name,
                    f"branch pin {entry.branch!r} is accepted only by a "
                    "development server: a branch head is unreleased and unsigned",
                )
        elif not entry.is_file and not (entry.version and entry.commit):
            raise CatalogueError(
                entry.name,
                "a git catalogue must pin both version and commit, or a branch",
            )
        if entry.name in seen:
            raise CatalogueError(entry.name, "duplicate catalogue name")
        seen.add(entry.name)
        entries.append(entry)
    return entries
