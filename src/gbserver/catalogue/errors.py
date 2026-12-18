#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Errors of catalogue resolution."""

from typing import Optional


class CatalogueError(ValueError):
    """A pinned catalogue cannot be fetched, verified, or does not have a step.

    A ``ValueError`` so that build validation, which reports any exception a
    step URI raises, shows the message.  The message names the catalogue, its
    version and commit, and the reason.

    Attributes:
        name: The catalogue's local name in the space.
        version: The pinned version ("" when unknown).
        commit: The pinned commit ("" when unknown).
        reason: Why resolution failed.
    """

    def __init__(
        self,
        name: str,
        reason: str,
        version: Optional[str] = "",
        commit: Optional[str] = "",
    ) -> None:
        """Build the error and its message.

        Args:
            name: The catalogue's local name in the space.
            reason: Why resolution failed.
            version: The pinned version.
            commit: The pinned commit.
        """
        self.name = name
        self.version = version or ""
        self.commit = commit or ""
        self.reason = reason
        super().__init__(
            f"catalogue {name!r} (version {self.version or 'n/a'}, "
            f"commit {self.commit or 'n/a'}): {reason}"
        )
