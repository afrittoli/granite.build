#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Errors of catalogue resolution."""

from typing import Optional


class CatalogueError(ValueError):
    """A channel step, a recipe or a lock cannot be used by a build.

    A ``ValueError`` so that build validation, which reports any exception a
    step URI raises, shows the message.  The message starts with what it is
    about, and its version and commit when they are known.

    Attributes:
        name: What the error is about: a channel's or a recipe's name, or a
            setting ("" when the reason says it).
        version: The version concerned ("" when unknown).
        commit: The commit concerned ("" when unknown).
        reason: What went wrong.
        explains_cause: The message says what the cause means, so a build's
            failure reason is this message and not that of the cause.
    """

    explains_cause = True

    def __init__(
        self,
        name: str,
        reason: str,
        version: Optional[str] = "",
        commit: Optional[str] = "",
    ) -> None:
        """Build the error and its message.

        Args:
            name: What the error is about.
            reason: What went wrong.
            version: The version concerned.
            commit: The commit concerned.
        """
        self.name = name
        self.version = version or ""
        self.commit = commit or ""
        self.reason = reason
        subject = name
        if self.version:
            subject += f" {self.version}"
        if self.commit:
            subject += f" (commit {self.commit})"
        super().__init__(f"{subject}: {reason}" if subject else reason)


class NoSuchStep(CatalogueError):
    """The channel has no step of the name a reference asks for."""
