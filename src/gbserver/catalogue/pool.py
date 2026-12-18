#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The catalogues a space pins, searched in order."""

import re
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
    override: bool = False

    @property
    def step_dir(self) -> Path:
        """The step's directory in the catalogue tree."""
        return self.catalogue.root / self.step.dir

    def lineage(self) -> Dict[str, Any]:
        """What build lineage records about this step's origin.

        Returns:
            Catalogue name, uri, version, commit, step name, major, content
            hash and signer (``unreleased`` for a live catalogue or a
            development pin), whether the catalogue is ``public`` or
            ``private``, the verification outcome (``verified``, ``failed``
            or ``off``) and the record source used, for a released catalogue
            the approval outcome (``approved``, ``missing``, ``failed`` or
            ``not-required``), approver and approval source, plus
            ``verification_errors`` when verification or the approval failed
            under ``warn``.  A development pin records an empty version and
            the commit it was served at; a branch pin adds ``branch``; a
            ``--with-step`` override adds ``override: true``.
        """
        entry = self.catalogue.entry
        unreleased = self.catalogue.unreleased
        record: Dict[str, Any] = {
            "catalogue": entry.name,
            "uri": scrub_url_credentials(entry.uri),
            "access": "private" if entry.is_private else "public",
            "version": "" if unreleased else entry.version,
            "commit": self.catalogue.commit if unreleased else entry.commit,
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
        if entry.branch:
            record["branch"] = entry.branch
        if self.override:
            record["override"] = True
        if self.catalogue.errors:
            record["verification_errors"] = list(self.catalogue.errors)
        return record


_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


class CataloguePool:
    """The ordered ``catalogues:`` of one space, and a build's step overrides.

    A pool lives as long as the space it was made for (one build run, or one
    validation); a catalogue is opened once per pool, so a branch pin's head
    is resolved once per build and every step of the build sees the same
    commit.
    """

    def __init__(
        self,
        entries: List[CatalogueEntry],
        resolver: CatalogueResolver,
        overrides: Optional[Dict[str, CatalogueEntry]] = None,
    ) -> None:
        """Create the pool; nothing is fetched until the first lookup.

        Args:
            entries: The pins, in the space's order.
            resolver: Opens the pins.
            overrides: Step name to the catalogue that step resolves from in
                this build, consulted before ``entries`` for that step only.
        """
        self.entries = list(entries)
        self.resolver = resolver
        self.overrides: Dict[str, CatalogueEntry] = dict(overrides or {})
        # Space pins by name; override entries by the entry itself, since
        # two builds on one thread may override a step with different uris.
        self._opened: Dict[str, OpenCatalogue] = {}
        self._opened_overrides: Dict[CatalogueEntry, OpenCatalogue] = {}

    def with_overrides(self, overrides: Dict[str, CatalogueEntry]) -> "CataloguePool":
        """A pool over the same pins and resolver, with ``overrides`` added.

        The new pool shares this pool's opened catalogues, so a pin opened by
        either is not opened again.
        """
        pool = CataloguePool(
            self.entries, self.resolver, {**self.overrides, **overrides}
        )
        pool._opened = self._opened
        pool._opened_overrides = self._opened_overrides
        return pool

    def without_overrides(self) -> "CataloguePool":
        """A pool over the same pins and resolver, without step overrides."""
        if not self.overrides:
            return self
        pool = CataloguePool(self.entries, self.resolver)
        pool._opened = self._opened
        return pool

    def resolved_commits(self) -> Dict[str, Dict[str, Dict[str, str]]]:
        """The commit each branch this pool followed resolved to.

        Returns:
            ``{"catalogues": {name: pin}, "overrides": {step: pin}}``, each pin
            ``{uri, branch, commit}``, for the space's branch pins and the
            ``@<branch>`` overrides opened so far.  Empty sections are left out.
        """

        def pin(opened: OpenCatalogue) -> Dict[str, str]:
            entry = opened.entry
            return {"uri": entry.uri, "branch": entry.branch, "commit": opened.commit}

        result: Dict[str, Dict[str, Dict[str, str]]] = {}
        catalogues = {
            name: pin(opened)
            for name, opened in self._opened.items()
            if opened.entry.branch and opened.commit
        }
        overrides = {}
        for step, entry in self.overrides.items():
            opened = self._opened_overrides.get(entry)
            if entry.branch and opened is not None and opened.commit:
                overrides[step] = pin(opened)
        if catalogues:
            result["catalogues"] = catalogues
        if overrides:
            result["overrides"] = overrides
        return result

    def with_recorded_commits(
        self, recorded: Dict[str, Dict[str, Dict[str, str]]]
    ) -> "CataloguePool":
        """A pool that opens recorded branch pins at their recorded commits.

        A recorded pin applies only to an entry with the same uri and branch;
        any other entry, including one whose space.yaml pin changed since the
        recording, is resolved again.  The new pool opens everything afresh.

        Args:
            recorded: As returned by :meth:`resolved_commits`.
        """

        def at_commit(entry: CatalogueEntry, pins: Dict, key: str) -> CatalogueEntry:
            pin = pins.get(key)
            if (
                not entry.branch
                or not isinstance(pin, dict)
                or pin.get("uri") != entry.uri
                or pin.get("branch") != entry.branch
                or not _COMMIT_RE.fullmatch(str(pin.get("commit") or ""))
            ):
                return entry
            return entry.model_copy(update={"commit": pin["commit"]})

        catalogues = recorded.get("catalogues") or {}
        overrides = recorded.get("overrides") or {}
        return CataloguePool(
            [at_commit(e, catalogues, e.name) for e in self.entries],
            self.resolver,
            {step: at_commit(e, overrides, step) for step, e in self.overrides.items()},
        )

    def validate(self) -> None:
        """Open every pinned catalogue now.

        Raises:
            CatalogueError: If any cannot be fetched, verified or accepted.
        """
        for entry in self.entries:
            self._open(entry)
        for entry in self.overrides.values():
            self._open_override(entry)

    def _open(self, entry: CatalogueEntry) -> OpenCatalogue:
        cached = self._opened.get(entry.name)
        if cached is not None:
            return cached
        opened = self.resolver.open(entry)
        # A live catalogue is read again at every resolution.
        if not opened.live:
            self._opened[entry.name] = opened
        return opened

    def _open_override(self, entry: CatalogueEntry) -> OpenCatalogue:
        cached = self._opened_overrides.get(entry)
        if cached is not None:
            return cached
        opened = self.resolver.open(entry, override=True)
        if not opened.live:
            self._opened_overrides[entry] = opened
        return opened

    def _lookup_override(
        self, entry: CatalogueEntry, name: str, major: Optional[int]
    ) -> CatalogueHit:
        opened = self._open_override(entry)
        step = opened.find_step(name, major)
        if step is None:
            majors = opened.majors(name)
            have = f"it has majors {majors}" if majors else "it has no such step"
            raise CatalogueError(
                entry.name,
                f"--with-step {name}={entry.uri}"
                + (f"@{entry.branch or entry.commit}" if not entry.is_file else "")
                + f": step {name}"
                + (f"@{major}" if major is not None else "")
                + f" is not in the override catalogue; {have}",
                "",
                opened.commit,
            )
        return CatalogueHit(opened, step, override=True)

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
        override = self.overrides.get(name)
        if override is not None:
            return self._lookup_override(override, name, major)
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
