#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The catalogues a space pins, searched in order."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from gbcommon.catalogue.release import StepRecord
from gbserver.catalogue.config import CatalogueEntry
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.resolver import CatalogueResolver, OpenCatalogue
from gbserver.utils.redaction import scrub_url_credentials


@dataclass(frozen=True)
class CatalogueHit:
    """A step found in a catalogue.

    Attributes:
        catalogue: The catalogue that has it.
        step: Its entry in the release record (or, for a live catalogue, as
            read from the working tree).
    """

    catalogue: OpenCatalogue
    step: StepRecord

    @property
    def step_dir(self) -> Path:
        """The step's directory in the catalogue tree."""
        return self.catalogue.root / self.step.dir

    def lineage(self) -> Dict[str, Any]:
        """What build lineage records about this step's origin.

        Returns:
            Catalogue name, uri, version, commit, step name, major, content
            hash and signer (``unreleased`` for a live catalogue), whether the
            catalogue is ``public`` or ``private``, the verification outcome
            (``verified``, ``failed`` or ``off``) and the record source used,
            for a released catalogue the approval outcome (``approved``,
            ``missing``, ``failed`` or ``not-required``), approver and
            approval source, and the ``channel`` (``git``, ``pypi`` or
            ``oci``) and pinned ``digest`` ("" for git), plus
            ``verification_errors`` when verification or the approval failed
            under ``warn``.
        """
        entry = self.catalogue.entry
        unreleased = self.catalogue.unreleased
        record: Dict[str, Any] = {
            "catalogue": entry.name,
            "uri": scrub_url_credentials(entry.uri),
            "access": "private" if entry.is_private else "public",
            "version": "" if unreleased else entry.version,
            "commit": "" if unreleased else entry.commit,
            "step": self.step.name,
            "major": self.step.major,
            "content_hash": self.step.content_hash,
            "signer": self.catalogue.signer,
            "record_source": "" if unreleased else self.catalogue.record_source,
        }
        if not unreleased:
            record["verification"] = self.catalogue.verification
            record["approval"] = self.catalogue.approval
            record["approver"] = self.catalogue.approver
            record["approval_source"] = self.catalogue.approval_source
            record["channel"] = entry.scheme
            record["digest"] = entry.pin_digest if entry.scheme != "git" else ""
        if self.catalogue.errors:
            record["verification_errors"] = list(self.catalogue.errors)
        return record


class CataloguePool:
    """The ordered ``catalogues:`` of one space."""

    def __init__(
        self, entries: List[CatalogueEntry], resolver: CatalogueResolver
    ) -> None:
        """Create the pool; nothing is fetched until the first lookup.

        Args:
            entries: The pins, in the space's order.
            resolver: Opens the pins.
        """
        self.entries = list(entries)
        self.resolver = resolver
        self._opened: Dict[str, OpenCatalogue] = {}

    def validate(self) -> None:
        """Open every pinned catalogue now.

        Raises:
            CatalogueError: If any cannot be fetched, verified or accepted.
        """
        for entry in self.entries:
            self._open(entry)

    def _open(self, entry: CatalogueEntry) -> OpenCatalogue:
        cached = self._opened.get(entry.name)
        if cached is not None:
            return cached
        opened = self.resolver.open(entry)
        # A live catalogue is read again at every resolution.
        if not opened.unreleased:
            self._opened[entry.name] = opened
        return opened

    def lookup(self, name: str, major: Optional[int] = None) -> Optional[CatalogueHit]:
        """Find step ``name`` (at ``major``, else its highest) in the pinned catalogues.

        Args:
            name: The step name, e.g. ``eval/toy-accuracy``.
            major: The major requested, or None for the highest.

        Returns:
            The step in the first catalogue that has it, or None when no
            catalogue has a step of that name.

        Raises:
            CatalogueError: If a catalogue cannot be opened, or some catalogue
                has the step but not at the requested major.
        """
        known_majors: Dict[str, List[int]] = {}
        holder: Optional[CatalogueEntry] = None
        for entry in self.entries:
            opened = self._open(entry)
            step = opened.find_step(name, major)
            if step is not None:
                return CatalogueHit(opened, step)
            majors = opened.majors(name)
            if majors:
                known_majors[entry.name] = majors
                holder = holder or entry
        if holder is not None:
            raise CatalogueError(
                holder.name,
                f"step {name} has no major {major}; available: "
                + ", ".join(f"{c}: {m}" for c, m in known_majors.items()),
                holder.version,
                holder.commit,
            )
        return None
