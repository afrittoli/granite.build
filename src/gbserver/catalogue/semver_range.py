#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""A small version-range parser for a channel's admission gate.

A range is a comma-separated list of clauses, each a comparison operator
(``>=``, ``>``, ``<=``, ``<``, ``==``) over a version of one to three
numbers, padded with zeros to ``MAJOR.MINOR.PATCH`` (``2`` is ``2.0.0``).
A version matches a range when every clause holds, so ``">=2,<3"`` admits
every 2.x release and nothing else.
"""

import re
from dataclasses import dataclass
from typing import Tuple

#: A version padded to three numbers: ``(MAJOR, MINOR, PATCH)``.
Version = Tuple[int, int, int]

# No leading zeros in a part: a version has exactly one spelling, so no
# "02" alias of "2" can exist.
_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*)){0,2}")

#: Two-character operators first, so ``>=`` is not read as ``>`` + ``=``.
_OPERATORS = ("==", ">=", "<=", ">", "<")


def parse_version(text: str) -> Version:
    """Parse a version of one to three numbers, padded with zeros.

    Args:
        text: The version, e.g. ``2``, ``2.1`` or ``2.1.3``.

    Returns:
        The version as ``(MAJOR, MINOR, PATCH)``.

    Raises:
        ValueError: If ``text`` is not one to three dot-separated numbers.
    """
    if not isinstance(text, str) or not _VERSION_RE.fullmatch(text):
        raise ValueError(
            f"a version must be one to three dot-separated numbers, got {text!r}"
        )
    numbers = [int(part) for part in text.split(".")]
    while len(numbers) < 3:
        numbers.append(0)
    return (numbers[0], numbers[1], numbers[2])


@dataclass(frozen=True)
class _Clause:
    """One comparison of a range, over a padded version."""

    operator: str
    version: Version

    def matches(self, version: Version) -> bool:
        """Whether ``version`` (padded) satisfies the comparison."""
        if self.operator == "==":
            return version == self.version
        if self.operator == ">=":
            return version >= self.version
        if self.operator == "<=":
            return version <= self.version
        if self.operator == ">":
            return version > self.version
        return version < self.version


@dataclass(frozen=True)
class Range:
    """A conjunction of comparison clauses; a version matches when all hold.

    Attributes:
        clauses: The clauses, in the order the range lists them.
    """

    clauses: Tuple[_Clause, ...]

    def matches(self, version: str) -> bool:
        """Whether a version satisfies every clause.

        Args:
            version: The version to test, e.g. ``2.1.3``.

        Raises:
            ValueError: If ``version`` is not one to three dot-separated
                numbers.
        """
        parsed = parse_version(version)
        return all(clause.matches(parsed) for clause in self.clauses)

    @property
    def baseline_major(self) -> int:
        """The smallest major a version in this range can have.

        The floor of the range: the highest major any ``>=``, ``>`` or ``==``
        clause bounds from below, or 1 when no clause does.  A gate with
        nothing admitted yet holds a new version back when its major
        exceeds this, so a channel cannot be initialised at an arbitrary
        high major and the first release starts at major 1.
        """
        floor: int | None = None
        for clause in self.clauses:
            if clause.operator in (">=", ">", "=="):
                floor = (
                    clause.version[0]
                    if floor is None
                    else max(floor, clause.version[0])
                )
        return 1 if floor is None else floor


def parse(text: str) -> Range:
    """Parse a comma-separated list of comparison clauses.

    Args:
        text: The range, e.g. ``">=2.0.0, <3"``; surrounding whitespace of a
            clause is ignored.

    Returns:
        The range.

    Raises:
        ValueError: If ``text`` is empty, or a clause does not start with one
            of the operators or does not end in a version.
    """
    if not isinstance(text, str) or not text.strip():
        raise ValueError("a range must be a non-empty comma-separated list of clauses")
    clauses = []
    for raw in text.split(","):
        clause = raw.strip()
        for operator in _OPERATORS:
            if clause.startswith(operator):
                try:
                    version = parse_version(clause[len(operator) :].strip())
                except ValueError as exc:
                    raise ValueError(f"invalid range clause {raw!r}: {exc}") from exc
                clauses.append(_Clause(operator=operator, version=version))
                break
        else:
            raise ValueError(
                f"invalid range clause {raw!r}: expected one of "
                f"{', '.join(_OPERATORS)} followed by a version"
            )
    return Range(clauses=tuple(clauses))
