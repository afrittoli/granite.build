#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The catalogues a space pins, searched in order."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from gbcommon.catalogue.release import StepRecord
from gbserver.catalogue.config import CatalogueEntry
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.recipe import Recipe, RecipePin
from gbserver.catalogue.resolver import (
    CatalogueRecord,
    CatalogueResolver,
    OpenCatalogue,
)
from gbserver.utils.logger import get_logger
from gbserver.utils.redaction import scrub_url_credentials

logger = get_logger(__name__)

#: The name of the default catalogue, reserved for the g.build team.
RESERVED_CATALOGUE_NAME = "gb"


def catalogue_key(entry: CatalogueEntry) -> str:
    """The space-local key of an entry: its ``name``, else its ``catalogue``."""
    return getattr(entry, "name", "") or getattr(entry, "catalogue", "") or entry.uri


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
    #: The recipe that pinned the step (``name``, ``source``, ``uri``,
    #: ``commit``, ``path``); None for a step the space pinned.
    recipe: Optional[Dict[str, str]] = None
    #: For a recipe pin, the space's own pin of the same uri.
    space_entry: Optional[CatalogueEntry] = None
    #: For a recipe pin, the commit the space's pin was served at, when known.
    space_commit: str = ""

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
            ``not-required``), approver and approval source, and the
            ``channel`` (``git``, ``pypi`` or ``oci``) and pinned ``digest``
            ("" for git), plus
            ``verification_errors`` when verification or the approval failed
            under ``warn``.  A development pin records an empty version and
            the commit it was served at; a branch pin adds ``branch``; a
            ``--with-step`` override adds ``override: true``.  Any other step
            records ``pinned_by`` (``space`` or ``recipe``); a recipe pin adds
            ``recipe`` and, when the space pins another release of the same
            uri, ``space_version`` and ``space_commit``, or ``space_branch``
            when the space follows a branch of that uri.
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
            record["channel"] = entry.scheme
            record["digest"] = entry.pin_digest if entry.scheme != "git" else ""
        if entry.branch:
            record["branch"] = entry.branch
        if self.override:
            record["override"] = True
        else:
            record["pinned_by"] = "recipe" if self.recipe is not None else "space"
        if self.recipe is not None:
            record["recipe"] = dict(self.recipe)
            space = self.space_entry
            if space is not None and (
                space.branch
                or space.version != entry.version
                or space.commit != entry.commit
            ):
                if space.branch:
                    record["space_branch"] = space.branch
                else:
                    if space.version:
                        record["space_version"] = space.version
                    space_commit = space.commit or self.space_commit
                    if space_commit:
                        record["space_commit"] = space_commit
        if self.catalogue.errors:
            record["verification_errors"] = list(self.catalogue.errors)
        return record


_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


class CataloguePool:
    """The ordered ``catalogues:`` of one space, a build's step overrides and recipe.

    A pool lives as long as the space it was made for (one build run, or one
    validation); a catalogue is opened once per pool, so a branch pin's head
    is resolved once per build and every step of the build sees the same
    commit.

    A step resolves from, in order: the build's ``--with-step`` override of
    it, the release the build's recipe pins it to, the space's catalogues.
    """

    def __init__(
        self,
        entries: List[CatalogueEntry],
        resolver: CatalogueResolver,
        overrides: Optional[Dict[str, CatalogueEntry]] = None,
        recipe: Optional[Recipe] = None,
    ) -> None:
        """Create the pool; nothing is fetched until the first lookup.

        Args:
            entries: The pins, in the space's order.
            resolver: Opens the pins.
            overrides: Step name to the catalogue that step resolves from in
                this build, consulted before ``entries`` for that step only.
            recipe: The build's recipe, consulted after ``overrides`` for the
                steps it pins.  Use :meth:`with_recipe`, which checks that the
                space lists every uri the recipe pins.
        """
        self.entries = list(entries)
        self.resolver = resolver
        self.overrides: Dict[str, CatalogueEntry] = dict(overrides or {})
        self.recipe = recipe
        # The record phase's results, keyed by the whole entry: an entry whose
        # pin changed is a different entry and is read again.  A record maps
        # to the tree it was checked against by (uri, key) in the store.
        self._records: Dict[CatalogueEntry, CatalogueRecord] = {}
        # Space pins by key; override entries by the entry itself, since two
        # builds on one thread may override a step with different uris;
        # recipe pins by the release they open.
        self._opened: Dict[str, OpenCatalogue] = {}
        self._opened_overrides: Dict[CatalogueEntry, OpenCatalogue] = {}
        self._opened_recipe: Dict[CatalogueEntry, OpenCatalogue] = {}
        # The recipe steps a lookup served, and those whose release differs
        # from the space's and were already reported.
        self._recipe_used: Set[str] = set()
        self._recipe_warned: Set[str] = set()

    def _derive(
        self,
        overrides: Optional[Dict[str, CatalogueEntry]],
        recipe: Optional[Recipe],
    ) -> "CataloguePool":
        """A pool over the same pins and resolver that shares what was read."""
        pool = CataloguePool(self.entries, self.resolver, overrides, recipe)
        pool._records = self._records
        pool._opened = self._opened
        pool._opened_overrides = self._opened_overrides
        pool._opened_recipe = self._opened_recipe
        if recipe is self.recipe:
            pool._recipe_used = self._recipe_used
            pool._recipe_warned = self._recipe_warned
        return pool

    def with_overrides(self, overrides: Dict[str, CatalogueEntry]) -> "CataloguePool":
        """A pool over the same pins and resolver, with ``overrides`` added.

        The new pool shares this pool's opened catalogues, so a pin opened by
        either is not opened again.
        """
        return self._derive({**self.overrides, **overrides}, self.recipe)

    def without_overrides(self) -> "CataloguePool":
        """A pool over the same pins and resolver, without step overrides."""
        if not self.overrides:
            return self
        return self._derive(None, self.recipe)

    def with_recipe(self, recipe: Recipe) -> "CataloguePool":
        """A pool over the same pins and resolver that resolves ``recipe``'s steps first.

        Raises:
            CatalogueError: If the recipe pins a uri the space does not list.
        """
        for pin in recipe.pins:
            self._space_entry(recipe, pin)
        return self._derive(self.overrides, recipe)

    def without_recipe(self) -> "CataloguePool":
        """A pool over the same pins and resolver, without a recipe."""
        if self.recipe is None:
            return self
        return self._derive(self.overrides, None)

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
        pool = CataloguePool(
            [at_commit(e, catalogues, catalogue_key(e)) for e in self.entries],
            self.resolver,
            {step: at_commit(e, overrides, step) for step, e in self.overrides.items()},
            self.recipe,
        )
        # Unchanged entries reuse the record phase's results; an entry whose
        # commit changed is read again (and a development pin's tree fetched).
        pool._records = self._records
        pool.load_records()
        return pool

    def load_records(self) -> None:
        """Read and verify every space pin's release record now.

        The trees are not fetched.  This is what a space load and a space
        save run, so a broken pin (an untrusted signature, a missing
        approval, a record naming another commit) refuses the space before
        any build uses it.  All failures are reported together.

        Raises:
            CatalogueError: Listing every pin that could not be read.
        """
        failures: List[str] = []
        seen: Dict[str, CatalogueEntry] = {}
        for entry in self.entries:
            key = catalogue_key(entry)
            if key == RESERVED_CATALOGUE_NAME:
                failures.append(f"catalogue name {key!r} is reserved")
            if key in seen:
                failures.append(
                    f"catalogue name {key!r} is taken in this space by another "
                    "catalogue"
                )
            seen.setdefault(key, entry)
            try:
                self._record(entry)
            except CatalogueError as exc:
                failures.append(str(exc))
        if failures:
            raise CatalogueError("catalogues", "; ".join(failures))

    def validate(self) -> None:
        """Read every record, then open every pinned tree, including the recipe's.

        The records are read first (all failures reported together); the
        trees are then fetched and checked, so validate catches a deleted or
        damaged tree a build would otherwise only fail on when it resolves a
        step from it.

        Raises:
            CatalogueError: If any cannot be fetched, verified or accepted.
        """
        self.load_records()
        for entry in self.entries:
            self._open(entry)
        for entry in self.overrides.values():
            self._open_override(entry)
        self.validate_recipe()

    def validate_recipe(self) -> List[str]:
        """Open every release the recipe pins, and check each has its steps.

        Returns:
            A warning for each pinned step no lookup of this pool has served
            (a step the build does not use).

        Raises:
            CatalogueError: If a pinned release cannot be fetched, verified or
                accepted, or lacks a step the recipe pins in it.
        """
        recipe = self.recipe
        if recipe is None:
            return []
        warnings = []
        for pin in recipe.pins:
            opened, _ = self._open_recipe_pin(recipe, pin)
            for name, major in pin.steps:
                if opened.find_step(name, major) is None:
                    raise self._missing_step(recipe, pin, opened, name, major)
                if name not in self._recipe_used and name not in self.overrides:
                    warnings.append(
                        f"recipe {recipe.name} pins {name}@{major}, which the "
                        "build does not use"
                    )
        return warnings

    def _record(self, entry: CatalogueEntry) -> CatalogueRecord:
        """The record phase's result for ``entry``, read at most once."""
        cached = self._records.get(entry)
        if cached is None:
            cached = self.resolver.open_record(entry)
            self._records[entry] = cached
        return cached

    def _open(self, entry: CatalogueEntry) -> OpenCatalogue:
        cached = self._opened.get(catalogue_key(entry))
        if cached is not None:
            return cached
        opened = self.resolver.open_tree(self._record(entry))
        # A live catalogue is read again at every resolution.
        if not opened.live:
            self._opened[catalogue_key(entry)] = opened
        return opened

    def _open_override(self, entry: CatalogueEntry) -> OpenCatalogue:
        cached = self._opened_overrides.get(entry)
        if cached is not None:
            return cached
        rec = self._records.get(entry)
        if rec is None:
            rec = self.resolver.open_record(entry, override=True)
            self._records[entry] = rec
        opened = self.resolver.open_tree(rec, override=True)
        if not opened.live:
            self._opened_overrides[entry] = opened
        return opened

    def _space_entry(self, recipe: Recipe, pin: RecipePin) -> CatalogueEntry:
        """The space's pin of the uri ``pin`` names.

        Raises:
            CatalogueError: If the space does not list the uri.
        """
        for entry in self.entries:
            if entry.identity_uri == pin.entry.identity_uri:
                return entry
        space = self.resolver.space_name or "(unnamed)"
        raise CatalogueError(
            pin.entry.name,
            f"recipe {recipe.name} pins {scrub_url_credentials(pin.entry.uri)}, "
            f"which space {space} does not list",
            pin.entry.version,
            pin.entry.commit,
        )

    def _open_recipe_pin(
        self, recipe: Recipe, pin: RecipePin
    ) -> Tuple[OpenCatalogue, CatalogueEntry]:
        """Open the release ``pin`` names, verified as the space's pin of its uri.

        The entry opened is the space's entry for the uri, with the recipe's
        version and commit: allowlist, record sources, signers, policy,
        approvals, credential and store scope apply unchanged.

        Returns:
            The opened release and the space's entry.
        """
        space_entry = self._space_entry(recipe, pin)
        if space_entry.is_file:
            # A live working tree has no releases: the recipe takes it as is.
            return self._open(space_entry), space_entry
        update = {
            "version": pin.entry.version,
            "commit": pin.entry.commit,
            "branch": "",
        }
        if space_entry.scheme in ("pypi", "oci"):
            # The release is named by the uri (==version, @digest) and digest.
            update.update(uri=pin.entry.uri, digest=pin.entry.digest)
        entry = space_entry.model_copy(update=update)
        if entry == space_entry:
            return self._open(space_entry), space_entry
        # Keyed on the whole entry: a PyPI pin's digest names the wheel.
        cached = self._opened_recipe.get(entry)
        if cached is None:
            cached = self.resolver.open_tree(self._record(entry))
            self._opened_recipe[entry] = cached
        return cached, space_entry

    def _missing_step(
        self,
        recipe: Recipe,
        pin: RecipePin,
        opened: OpenCatalogue,
        name: str,
        major: int,
    ) -> CatalogueError:
        entry = opened.entry
        majors = opened.majors(name)
        have = f"it has majors {majors}" if majors else "it has no such step"
        return CatalogueError(
            entry.name,
            f"recipe {recipe.name} pins {name}@{major} to {pin.entry.name} "
            f"{pin.entry.version or pin.entry.uri}, which does not have it; {have}",
            entry.version,
            entry.commit,
        )

    def _lookup_recipe(
        self,
        recipe: Recipe,
        pin: RecipePin,
        pinned: int,
        name: str,
        major: Optional[int],
    ) -> CatalogueHit:
        if major is not None and major != pinned:
            raise CatalogueError(
                pin.entry.name,
                f"build asks {name}@{major}; recipe {recipe.name} pins @{pinned}",
                pin.entry.version,
                pin.entry.commit,
            )
        opened, space_entry = self._open_recipe_pin(recipe, pin)
        step = opened.find_step(name, pinned)
        if step is None:
            raise self._missing_step(recipe, pin, opened, name, pinned)
        self._recipe_used.add(name)
        space_opened = self._opened.get(catalogue_key(space_entry))
        space_commit = space_opened.commit if space_opened is not None else ""
        if (
            not space_entry.is_file
            and (
                space_entry.version != opened.entry.version
                or space_entry.commit != opened.entry.commit
            )
            and name not in self._recipe_warned
        ):
            self._recipe_warned.add(name)
            space_release = space_entry.version or (
                f"branch {space_entry.branch}"
                if space_entry.branch
                else space_entry.commit
            )
            logger.warning(
                "recipe %s pins %s %s, the space pins %s; %s@%s comes from %s",
                recipe.name,
                pin.entry.name,
                opened.entry.version,
                space_release,
                name,
                pinned,
                opened.entry.version,
            )
        return CatalogueHit(
            opened,
            step,
            recipe={
                "name": recipe.name,
                "source": "local",
                "uri": "",
                "commit": "",
                "path": "",
            },
            space_entry=space_entry,
            space_commit=space_commit,
        )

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

        A step the build's recipe pins comes from the release the recipe
        names, at the major it pins, and from nowhere else.

        Args:
            name: The step name, e.g. ``eval/toy-accuracy``.
            major: The major requested, or None for the highest (for a step
                the recipe pins, the pinned major).

        Returns:
            The step in the first catalogue that has it, or None when no
            catalogue has a step of that name.

        Raises:
            CatalogueError: If a catalogue cannot be opened, some catalogue
                has the step but not at the requested major, or the recipe
                pins the step at another major or to a release that lacks it.
        """
        override = self.overrides.get(name)
        if override is not None:
            return self._lookup_override(override, name, major)
        if self.recipe is not None:
            found = self.recipe.step_pin(name)
            if found is not None:
                pin, pinned = found
                return self._lookup_recipe(self.recipe, pin, pinned, name, major)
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
