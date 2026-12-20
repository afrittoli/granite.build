#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The catalogues a space pins, searched in order."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import yaml

from gbcommon.catalogue.mappings import RESERVED_CATALOGUE_NAME
from gbcommon.catalogue.release import StepRecord
from gbcommon.catalogue.source import canonical_source, same_source
from gbserver.catalogue.config import CatalogueEntry, check_catalogue_key
from gbserver.catalogue.errors import CatalogueError
from gbserver.catalogue.recipe import Recipe, RecipePin
from gbserver.catalogue.resolver import (
    CatalogueRecord,
    CatalogueResolver,
    FAILED,
    OpenCatalogue,
)
from gbserver.utils.logger import get_logger
from gbserver.utils.redaction import scrub_url_credentials

logger = get_logger(__name__)


def catalogue_key(entry: CatalogueEntry) -> str:
    """The space-local key of an entry: its ``name``, else its ``catalogue``."""
    return getattr(entry, "name", "") or getattr(entry, "catalogue", "") or entry.uri


def declared_namespace(entry: CatalogueEntry) -> str:
    """The catalogue name the space.yaml pin itself declares, or ``""``.

    A released pin's record is checked (``check_record_identity``, on every
    channel) to name the catalogue the entry declares: its ``catalogue``
    when given, else its local ``name``.  For such an entry the namespace a
    qualified reference resolves under is known without reading the record,
    so a lookup for another namespace need not read it (an unreachable or
    unverifiable pin then cannot block that lookup).

    A live ``file://`` tree and a development pin are never identity-checked:
    the tree's ``catalogue.yaml`` names the catalogue, whatever local key the
    entry is filed under.  A source-uri alias (``name`` a URI) and a keyless
    entry (neither ``name`` nor ``catalogue``) take their name from the
    record too.  All of these declare no name here: they are candidates for
    every namespace.

    Args:
        entry: A space pin.

    Returns:
        The catalogue name the pin declares, or ``""`` when only the record
        (or the tree) names it.
    """
    if entry.is_file or entry.is_development_pin:
        return ""
    if entry.catalogue:
        return entry.catalogue
    name = entry.name
    if name and "://" not in name:
        return name
    return ""


def mapping_target_matches(
    entry: CatalogueEntry, target: str, record_source: str = ""
) -> bool:
    """Whether a mapping ``target`` names ``entry``.

    A target names an entry by its local key, or by its source: the
    canonical source of its uri, the entry's own ``source`` pin, or the
    release record's signed ``source``, all compared with
    :func:`gbcommon.catalogue.source.same_source`.
    """
    if catalogue_key(entry) == target:
        return True
    sources = [entry.source, record_source]
    try:
        sources.append(canonical_source(entry.uri))
    except ValueError:
        pass
    return any(source and same_source(source, target) for source in sources)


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
    #: ``commit``, ``path``, ``sha256`` of the recipe.yaml bytes); None for a
    #: step the space pinned.
    recipe: Optional[Dict[str, str]] = None
    #: For a recipe pin, the space's own pin of the same uri.
    space_entry: Optional[CatalogueEntry] = None
    #: For a recipe pin, the commit the space's pin was served at, when known.
    space_commit: str = ""
    #: The namespace used to qualify the step reference, if any.
    namespace: Optional[str] = None
    #: The mapping target that chose the catalogue, if a mapping was used.
    mapping_target: Optional[str] = None
    #: The origin of the mapping (``run-flag``, ``space-default`` or
    #: ``commit``) that chose the catalogue, if one did.
    mapping_origin: Optional[str] = None

    @property
    def step_dir(self) -> Path:
        """The step's directory in the catalogue tree."""
        return self.catalogue.root / self.step.dir

    @property
    def catalogue_namespace(self) -> str:
        """The namespace this step's catalogue is known by in the space.

        The namespace a qualified reference used, when there was one, else
        the release record's ``catalogue`` name, or, for a live ``file://``
        working tree or a development pin, the ``name`` of its
        ``catalogue.yaml``.
        """
        if self.namespace is not None:
            return self.namespace
        if self.catalogue.record is not None:
            return self.catalogue.record.catalogue
        return _tree_catalogue_name(self.catalogue.root)

    def lineage(self) -> Dict[str, Any]:
        """What build lineage records about this step's origin.

        Returns:
            Catalogue name, uri, version, commit, step name, major, content
            hash and signer (``unreleased`` for a live catalogue or a
            development pin), whether the catalogue is ``public`` or
            ``private``, the verification outcome (``verified``, ``failed``
            or ``off``) and the record source used, the ``location`` the
            tree was fetched from (a mirror's location when one was used),
            for a released catalogue
            the approval outcome (``approved``, ``missing``, ``failed`` or
            ``not-required``), approver and approval source, and the
            ``channel`` (``git``, ``pypi`` or ``oci``) and pinned ``digest``
            ("" for git), plus
            ``verification_errors`` when verification or the approval failed
            under ``warn``.  A development pin records an empty version and
            the commit it was served at; a branch pin adds ``branch``; a
            ``--with-step`` override adds ``override: true``.  Any other step
            records ``pinned_by`` (``space`` or ``recipe``); a recipe pin adds
            ``recipe`` (``name``, ``source``, ``uri``, ``commit``, ``path``
            and the ``sha256`` of the recipe.yaml bytes) and, when the space
            pins another release of the same uri, ``space_version`` and
            ``space_commit``, or ``space_branch``
            when the space follows a branch of that uri.  Every catalogue
            step adds ``resolution`` (``catalogue``), ``namespace`` (the
            catalogue's name in the space),
            ``local_name`` (the entry key) and ``source`` (the record's
            source, or the entry's for an unreleased catalogue); when a
            mapping (``run-flag``, ``space-default``) or
            ``--disambiguate-by-commit`` (``commit``) chose the catalogue,
            adds ``mapping`` with ``target`` and ``origin``.
        """
        entry = self.catalogue.entry
        unreleased = self.catalogue.unreleased
        record: Dict[str, Any] = {
            "catalogue": entry.key
            or (
                self.catalogue.record.catalogue
                if self.catalogue.record is not None
                else entry.name
            ),
            "uri": scrub_url_credentials(entry.uri),
            "access": "private" if entry.is_private else "public",
            "version": "" if unreleased else entry.version,
            "commit": self.catalogue.commit if unreleased else entry.commit,
            "step": self.step.name,
            "major": self.step.major,
            "content_hash": self.step.content_hash,
            "signer": self.catalogue.signer,
            "record_source": "" if unreleased else self.catalogue.record_source,
            "location": self.catalogue.location,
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
        # Every catalogue step records the namespace it was served under,
        # its local name and its source, and that it resolved from a
        # catalogue (space steps and builtins record their own resolution).
        record["resolution"] = "catalogue"
        record["namespace"] = self.catalogue_namespace
        record["local_name"] = catalogue_key(entry)
        record["source"] = (
            self.catalogue.record.source if not unreleased else entry.source or ""
        )
        # A mapping (or the commit disambiguation) that chose the catalogue.
        if self.mapping_target is not None and self.mapping_origin is not None:
            record["mapping"] = {
                "target": self.mapping_target,
                "origin": self.mapping_origin,
            }
        if self.catalogue.errors:
            record["verification_errors"] = list(self.catalogue.errors)
        return record


_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


def _recorded_key(entry: CatalogueEntry) -> str:
    """The key an entry's resolved branch commit is recorded under.

    The entry's key, else its uri: an entry with no key of its own (its
    record names the catalogue) cannot be keyed before it is opened, and the
    uri plus branch already name the pin uniquely.
    """
    return entry.key or entry.uri


def _tree_catalogue_name(root: Path) -> str:
    """The ``name`` of a catalogue tree's ``catalogue.yaml``, or "".

    A live ``file://`` working tree has no release record; its catalogue.yaml
    names the catalogue it holds.
    """
    try:
        data = yaml.safe_load((Path(root) / "catalogue.yaml").read_text("utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return ""
    return str(data.get("name") or "") if isinstance(data, dict) else ""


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
        mappings: Optional[Dict[str, str]] = None,
        by_commit: bool = False,
        mapping_origins: Optional[Dict[str, str]] = None,
        mappings_locked: bool = False,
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
            mappings: The space's default namespace mappings
                (``catalogue_mappings:``), ``{namespace: key or source uri}``;
                a build's ``--catalogue`` flags layer over them
                (:meth:`with_mappings`).
            by_commit: Whether ``--disambiguate-by-commit`` was given: a
                recipe-pinned step may then pick the candidate whose record
                phase matches the recipe's commit.
            mapping_origins: Which dict each mapping in force came from
                (``run-flag`` or ``space-default``); defaults to
                ``space-default`` for every mapping.
            mappings_locked: Whether this space's ``catalogue_mappings_locked:``
                refuses a build's ``--catalogue`` overriding a saved default.
        """
        self.entries = list(entries)
        self.resolver = resolver
        self.overrides: Dict[str, CatalogueEntry] = dict(overrides or {})
        self.recipe = recipe
        # The space's own ``catalogue_mappings:`` (never removed by a build's
        # ``--catalogue`` flags, which layer over them) and the mappings in
        # force, run flags over the space's defaults.
        self.space_mappings: Dict[str, str] = dict(mappings or {})
        self.mappings: Dict[str, str] = dict(mappings or {})
        self.mapping_origins: Dict[str, str] = (
            dict(mapping_origins)
            if mapping_origins is not None
            else {namespace: "space-default" for namespace in self.mappings}
        )
        self.mappings_locked = bool(mappings_locked)
        self.by_commit = bool(by_commit)
        # The record phase's results, keyed by the whole entry: an entry whose
        # pin changed is a different entry and is read again.  A record maps
        # to the tree it was checked against by (uri, key) in the store.
        self._records: Dict[CatalogueEntry, CatalogueRecord] = {}
        # Space pins by key; override entries by the entry itself, since two
        # builds on one thread may override a step with different uris;
        # recipe pins by the release they open.
        self._opened: Dict[str, OpenCatalogue] = {}
        self._derived_keys: Dict[CatalogueEntry, str] = {}
        self._opened_overrides: Dict[CatalogueEntry, OpenCatalogue] = {}
        self._opened_recipe: Dict[CatalogueEntry, OpenCatalogue] = {}
        # The recipe steps a lookup served, and those whose release differs
        # from the space's and were already reported.
        self._recipe_used: Set[str] = set()
        self._recipe_warned: Set[str] = set()
        # The namespaces a lookup resolved, and what each resolved to, for
        # the build's record (see :meth:`resolved_mappings`).
        self._resolved_namespaces: Dict[str, Dict[str, str]] = {}

    def _derive(
        self,
        overrides: Optional[Dict[str, CatalogueEntry]],
        recipe: Optional[Recipe],
        mappings: Optional[Dict[str, str]] = None,
        by_commit: Optional[bool] = None,
        mapping_origins: Optional[Dict[str, str]] = None,
        mappings_locked: Optional[bool] = None,
    ) -> "CataloguePool":
        """A pool over the same pins and resolver that shares what was read.

        ``mappings``, ``by_commit`` and ``mapping_origins`` default to this
        pool's.  The derived pool keeps this pool's space defaults
        (``space_mappings``); a ``mappings`` given here is the effective
        mapping in force.
        """
        same_mappings = mappings is None
        if mapping_origins is None:
            mapping_origins = (
                self.mapping_origins
                if same_mappings
                else {namespace: "space-default" for namespace in mappings or {}}
            )
        pool = CataloguePool(
            self.entries,
            self.resolver,
            overrides,
            recipe,
            self.mappings if same_mappings else mappings,
            self.by_commit if by_commit is None else by_commit,
            mapping_origins=mapping_origins,
            mappings_locked=(
                self.mappings_locked if mappings_locked is None else mappings_locked
            ),
        )
        pool.space_mappings = self.space_mappings
        pool._records = self._records
        pool._opened = self._opened
        pool._derived_keys = self._derived_keys
        pool._opened_overrides = self._opened_overrides
        pool._opened_recipe = self._opened_recipe
        pool._resolved_namespaces = self._resolved_namespaces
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

    def with_mappings(
        self,
        mappings: Dict[str, str],
        by_commit: bool = False,
        origins: Optional[Dict[str, str]] = None,
    ) -> "CataloguePool":
        """A pool over the same pins and resolver that resolves namespaces
        per ``mappings``, with ``--disambiguate-by-commit`` when given.

        The mappings layer over the space's own ``catalogue_mappings:``
        (a run flag for a namespace wins over the space's default for it).
        ``origins`` records which dict each effective mapping came from
        (``run-flag`` or ``space-default``); without it, every namespace in
        ``mappings`` is a run flag and the rest are space defaults.  The new
        pool shares this pool's opened catalogues, so a pin opened by either
        is not opened again.
        """
        run = dict(mappings or {})
        merged = {**self.space_mappings, **run}
        if origins is None:
            origins = {
                namespace: "run-flag" if namespace in run else "space-default"
                for namespace in merged
            }
        else:
            origins = {
                namespace: origins.get(namespace, "space-default")
                for namespace in merged
            }
        return self._derive(
            self.overrides,
            self.recipe,
            mappings=merged,
            by_commit=by_commit,
            mapping_origins=origins,
        )

    def without_mappings(self) -> "CataloguePool":
        """A pool over the same pins and resolver, without run mappings.

        The space's own ``catalogue_mappings:`` stay in force: only the
        mappings a build's ``--catalogue`` flags added are removed.
        """
        if not self.mappings and not self.by_commit:
            return self
        return self._derive(
            self.overrides,
            self.recipe,
            mappings={},
            by_commit=False,
            mapping_origins={},
        )

    def resolved_mappings(self) -> Dict[str, Dict[str, str]]:
        """The namespaces this pool resolved, and what each resolved to.

        Returns:
            ``{namespace: {key, source, origin, target}}`` for every
            namespace a mapping (``run-flag``, ``space-default``) or
            ``--disambiguate-by-commit`` (``commit``) chose the catalogue
            of.  Empty while no mapping was used.
        """
        return dict(self._resolved_namespaces)

    def resolved_commits(self) -> Dict[str, Dict[str, Dict[str, str]]]:
        """The commit each branch this pool followed resolved to.

        Returns:
            ``{"catalogues": {key: pin}, "overrides": {step: pin}}``, each pin
            ``{uri, branch, commit}``, for the space's branch pins (keyed by
            the entry's key, else its uri) and the ``@<branch>`` overrides
            opened so far.  Empty sections are left out.
        """

        def pin(opened: OpenCatalogue) -> Dict[str, str]:
            entry = opened.entry
            return {"uri": entry.uri, "branch": entry.branch, "commit": opened.commit}

        result: Dict[str, Dict[str, Dict[str, str]]] = {}
        catalogues = {
            _recorded_key(opened.entry): pin(opened)
            for opened in self._opened.values()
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
            self.mappings,
            self.by_commit,
            mapping_origins=self.mapping_origins,
            mappings_locked=self.mappings_locked,
        )
        pool.space_mappings = self.space_mappings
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
        any build uses it.  Each entry's key is settled here too: an entry
        with neither ``name`` nor ``catalogue`` takes it from its record
        (or, for a live tree, its ``catalogue.yaml``), so a reserved or
        duplicate key is refused before any build uses it.  All failures
        are reported together.

        Raises:
            CatalogueError: Listing every pin that could not be read.
        """
        failures: List[str] = []
        seen: Dict[str, CatalogueEntry] = {}
        for entry in self.entries:
            try:
                rec = self._record(entry)
            except CatalogueError as exc:
                failures.append(str(exc))
                # No record to take a key from; the entry's own key, if any,
                # is still checked.  The failed record already refuses the
                # space, so a keyless entry needs no key here.
                key = entry.name or entry.catalogue
            else:
                key = (
                    entry.name
                    or entry.catalogue
                    or (rec.record.catalogue if rec.record is not None else "")
                    or (_tree_catalogue_name(rec.root) if rec.root else "")
                )
            if not key:
                continue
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
        key = catalogue_key(entry)
        cached = self._opened.get(key)
        if cached is not None:
            if cached.entry != entry:
                # Two entries of one space filed under one key; the parse of
                # the space's catalogues refuses this, a hand-built pool may
                # not.
                check_catalogue_key(
                    key,
                    self.resolver.space_name,
                    entry.version,
                    entry.commit,
                    taken=True,
                )
            return cached
        opened = self.resolver.open_tree(self._record(entry))
        # A live catalogue is read again at every resolution.
        if opened.live:
            return opened
        if not entry.key:
            # An entry with no key of its own takes it from its record,
            # where it is checked like an entry's own key.
            key = self._derived_key(entry, opened)
            self._derived_keys[entry] = key
        self._opened[key] = opened
        return opened

    def _namespace_of(self, entry: CatalogueEntry) -> str:
        """The namespace a qualified ``space://steps/<namespace>:`` uses.

        The release record's ``catalogue`` name, or, for a live ``file://``
        working tree or a development pin (no release record), the ``name``
        of its ``catalogue.yaml``.

        Args:
            entry: A space pin.

        Returns:
            The catalogue name, or ``""`` when the tree names none.
        """
        record = self._record(entry)
        if record.record is not None:
            return record.record.catalogue
        root = record.root
        if root is None:
            root = self._open(entry).root
        return _tree_catalogue_name(root)

    def _mapping_matches(self, entry: CatalogueEntry, target: str) -> bool:
        """Whether a mapping ``target`` names ``entry``.

        A target names an entry by its local key, or by its source: the
        entry's own ``source`` pin, the release record's signed ``source``,
        or the canonical source of its uri, all compared with
        :func:`gbcommon.catalogue.source.same_source`.
        """
        return mapping_target_matches(entry, target, self._record(entry).source)

    def _mapping_verification_error(self, entry: CatalogueEntry) -> str:
        """Why a mapping may not choose ``entry``, or ``""``.

        A pin whose release record failed verification is only served under
        ``warn``; a mapping must not choose it (its lineage would carry
        ``verification_errors``).
        """
        record = self._record(entry)
        if record.verification == FAILED or record.errors:
            return "; ".join(record.errors) or "release record verification failed"
        return ""

    def _recipe_commit_pin(
        self, candidates: List[CatalogueEntry]
    ) -> Optional[RecipePin]:
        """The recipe pin, with a commit, of one of ``candidates``, or None.

        Only consulted under ``--disambiguate-by-commit``: the pin must name
        a commit and pin a uri one of the candidates resolves.
        """
        if not self.by_commit or self.recipe is None:
            return None
        for pin in self.recipe.pins:
            if not pin.entry.commit:
                continue
            if any(
                entry.identity_uri == pin.entry.identity_uri
                for entry in candidates
            ):
                return pin
        return None

    def _record_namespace(
        self,
        namespace: str,
        entry: CatalogueEntry,
        target: str,
        origin: str,
    ) -> None:
        """Record what a qualified reference to ``namespace`` resolved to.

        Args:
            namespace: The namespace a lookup qualified a step with.
            entry: The candidate it resolved from.
            target: The mapping target, or the entry's key when the commit
                disambiguation picked it.
            origin: ``run-flag``, ``space-default`` or ``commit``.
        """
        try:
            source = canonical_source(entry.uri)
        except ValueError:
            source = entry.source or ""
        self._resolved_namespaces[namespace] = {
            "key": catalogue_key(entry),
            "source": source,
            "origin": origin,
            "target": target,
        }

    def _pick_namespace_candidate(
        self, namespace: str, candidates: List[CatalogueEntry]
    ) -> Tuple[CatalogueEntry, Optional[RecipePin], Optional[str], Optional[str]]:
        """The candidate a qualified reference to ``namespace`` resolves from.

        A mapping in force (a build's ``--catalogue`` flag over the space's
        ``catalogue_mappings:``) picks the candidate its target names; with
        no mapping, ``--disambiguate-by-commit`` picks, for a recipe-pinned
        catalogue with a commit, the candidate whose commit equals the
        recipe pin's.  With neither, several candidates keep the part-1
        refusal.

        Returns:
            The entry, the recipe pin whose commit picked it (else None),
            and the mapping ``target`` and ``origin`` when a mapping or the
            commit disambiguation chose the entry (else None, None).

        Raises:
            CatalogueError: When a mapping's target names no candidate, or
                several candidates remain with no mapping to disambiguate
                them.
        """
        target = self.mappings.get(namespace)
        if target is not None:
            matched = [
                entry for entry in candidates if self._mapping_matches(entry, target)
            ]
            if not matched:
                names = ", ".join(entry.key or entry.uri for entry in candidates)
                raise CatalogueError(
                    namespace,
                    f"mapping {namespace}={target!r}: no catalogue named "
                    f"{namespace!r} with that key or source in space "
                    f"{self.resolver.space_name or '(unnamed)'} ({names})",
                    "",
                    "",
                )
            if len(matched) > 1:
                names = ", ".join(entry.key or entry.uri for entry in matched)
                raise CatalogueError(
                    namespace,
                    f"mapping {namespace}={target!r} matches multiple catalogues "
                    f"in space {self.resolver.space_name or '(unnamed)'} ({names})",
                    "",
                    "",
                )
            entry = matched[0]
            refusal = self._mapping_verification_error(entry)
            if refusal:
                raise CatalogueError(
                    namespace,
                    f"mapping {namespace}={target!r} chooses catalogue "
                    f"{entry.key or entry.uri!r}, which is only accepted under "
                    f"policy warn: {refusal}",
                    entry.version,
                    entry.commit,
                )
            origin = self.mapping_origins.get(namespace, "space-default")
            self._record_namespace(namespace, entry, target, origin)
            return entry, None, target, origin
        if len(candidates) == 1:
            # No mapping chose it: nothing to record, and no mapping in
            # the step's lineage.
            return candidates[0], None, None, None
        pin = self._recipe_commit_pin(candidates)
        if pin is not None:
            matched = [
                entry
                for entry in candidates
                if entry.identity_uri == pin.entry.identity_uri
                and entry.version
                and entry.commit
                and entry.commit == pin.entry.commit
            ]
            if len(matched) > 1:
                names = ", ".join(entry.key or entry.uri for entry in matched)
                raise CatalogueError(
                    namespace,
                    f"recipe {self.recipe.name} pins {pin.entry.name} at commit "
                    f"{pin.entry.commit}, which matches several catalogues named "
                    f"{namespace!r} in space "
                    f"{self.resolver.space_name or '(unnamed)'} ({names}); "
                    f"give --catalogue {namespace}=<name or source>",
                    "",
                    "",
                )
            if matched:
                entry = matched[0]
                refusal = self._mapping_verification_error(entry)
                if refusal:
                    raise CatalogueError(
                        namespace,
                        f"recipe {self.recipe.name} pins {pin.entry.name} at "
                        f"commit {pin.entry.commit}, which is only accepted "
                        f"under policy warn: {refusal}",
                        entry.version,
                        entry.commit,
                    )
                self._record_namespace(
                    namespace, entry, catalogue_key(entry), "commit"
                )
                return entry, pin, catalogue_key(entry), "commit"
        names = ", ".join(entry.key or entry.uri for entry in candidates)
        raise CatalogueError(
            namespace,
            f"namespace {namespace!r} has aliases in space "
            f"{self.resolver.space_name or '(unnamed)'} ({names}); "
            f"give --catalogue {namespace}=<name or source> or save a default "
            "with gb catalogue map",
            "",
            "",
        )

    def _derived_key(self, entry: CatalogueEntry, opened: OpenCatalogue) -> str:
        """The key a keyless entry takes from its release record.

        The record's ``catalogue`` name — or, for a live ``file://`` working
        tree with no record, the ``name`` of its ``catalogue.yaml`` — refused
        when it is reserved or another entry of the space already holds it.

        Raises:
            CatalogueError: When the record names no catalogue, the reserved
                ``gb``, or a key another entry took.
        """
        name = (
            opened.record.catalogue
            if opened.record is not None
            else _tree_catalogue_name(opened.root)
        )
        if not name:
            raise CatalogueError(
                entry.uri,
                "the catalogue record names no catalogue",
                "",
                opened.commit,
            )
        check_catalogue_key(
            name,
            self.resolver.space_name,
            entry.version,
            entry.commit or opened.commit,
            taken=name in self._opened
            or any(other.key == name for other in self.entries),
        )
        return name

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
            entry.key or entry.uri,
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
                "source": recipe.source,
                "uri": "",
                "commit": "",
                "path": "",
                "sha256": recipe.sha256,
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

    def lookup_unqualified(
        self, name: str, major: Optional[int] = None
    ) -> Optional[CatalogueHit]:
        """Find step ``name`` in the build's overlays, never the space's pins.

        An unqualified ``space://steps/<name>`` resolves from the space's own
        steps (legacy resolution: the space's own ``steps/``, ``base_uris``
        and builtins), never from the space's pinned catalogues.  A
        ``--with-step`` override or a recipe pin is a per-build directive
        rather than a pinned catalogue, so it still applies to the
        unqualified name.

        Args:
            name: The step name, e.g. ``eval/toy-accuracy``.
            major: The major requested, or None for the highest (for a step
                the recipe pins, the pinned major).

        Returns:
            The override's or recipe's hit, or None when neither names the
            step (the caller resolves the space's own steps).

        Raises:
            CatalogueError: If the override or recipe cannot serve the step.
        """
        override = self.overrides.get(name)
        if override is not None:
            return self._lookup_override(override, name, major)
        if self.recipe is not None:
            found = self.recipe.step_pin(name)
            if found is not None:
                pin, pinned = found
                return self._lookup_recipe(self.recipe, pin, pinned, name, major)
        return None

    def catalogue_step_namespaces(
        self, name: str, major: Optional[int] = None
    ) -> List[Tuple[str, int]]:
        """The pinned catalogues that have ``name``, as ``(namespace, major)``.

        ``namespace`` is the name a qualified
        ``space://steps/<namespace>:<step>`` uses (:meth:`_namespace_of`).
        When ``major`` is given, only catalogues that have that major are
        listed; otherwise each catalogue is listed with its highest major.
        Entries are in the space's pin order.

        Args:
            name: The step name, e.g. ``eval/toy-accuracy``.
            major: The requested major, or None for each catalogue's highest.

        Returns:
            ``(namespace, major)`` for every pinned catalogue that has the
            step, in pin order.  Empty when none has it.
        """
        found: List[Tuple[str, int]] = []
        for entry in self.entries:
            opened = self._open(entry)
            step = opened.find_step(name, major)
            if step is None:
                continue
            found.append((self._namespace_of(entry), step.major))
        return found

    def lookup(
        self, name: str, major: Optional[int] = None, namespace: Optional[str] = None
    ) -> Optional[CatalogueHit]:
        """Find step ``name`` (at ``major``, else its highest) in the pinned catalogues.

        A step the build's recipe pins comes from the release the recipe
        names, at the major it pins, and from nowhere else.

        Args:
            name: The step name, e.g. ``eval/toy-accuracy``.
            major: The major requested, or None for the highest (for a step
                the recipe pins, the pinned major).
            namespace: Optional catalogue namespace to restrict the search
                to. When given, only entries whose record's ``catalogue``
                field equals ``namespace`` are searched; an entry whose
                space.yaml pin declares another catalogue name
                (:func:`declared_namespace`) is skipped without reading its
                record, so it cannot block the lookup.  An entry that
                declares no name (a live tree, a development pin, a
                source-uri alias or a keyless pin) is a candidate for every
                namespace, and a candidate whose record cannot be read fails
                the lookup.  When ``namespace`` is the reserved name ``gb``,
                the lookup is refused: no pinned catalogue may be named it.
                When None (the default), all space-pinned catalogues are
                searched in order.

        Returns:
            The step in the first matching catalogue that has it, or None when
            no matching catalogue has a step of that name.

        Raises:
            CatalogueError: If a catalogue cannot be opened, some matching
                catalogue has the step but not at the requested major, or the
                recipe pins the step at another major or to a release that
                lacks it.  When ``namespace`` is given and no entry's record
                names that namespace, a ``CatalogueError`` is raised naming
                the namespace; a candidate entry whose record cannot be read
                fails the lookup the same way, after being logged.  When
                more than one entry's record names the namespace, the
                mapping in force (a build's ``--catalogue`` flag over the
                space's ``catalogue_mappings:``) picks one, or, under
                ``--disambiguate-by-commit``, the recipe pin's commit; with
                neither, a ``CatalogueError`` is raised saying a mapping is
                required.  A mapping whose target names no candidate of the
                namespace is an error naming the namespace, the target and
                the candidates.
        """
        # The reserved namespace "gb" names no pinned catalogue: it is
        # refused like any namespace no entry's record names.
        if namespace == RESERVED_CATALOGUE_NAME:
            raise CatalogueError(
                namespace,
                f"the namespace {RESERVED_CATALOGUE_NAME!r} is reserved for "
                "the Granite.build project",
                "",
                "",
            )

        # When a namespace is given, find candidates whose record names it.
        if namespace is not None:
            candidates: List[CatalogueEntry] = []
            for entry in self.entries:
                declared = declared_namespace(entry)
                if declared and declared != namespace:
                    # The pin is declared under another name in space.yaml,
                    # and its record is checked to name that one: it cannot
                    # serve this namespace, so its record is not read (an
                    # unreachable or unverifiable pin does not block the
                    # lookup of a namespace it cannot serve).
                    continue
                try:
                    serves = self._namespace_of(entry) == namespace
                except CatalogueError as exc:
                    # The record cannot be read.  The entry's name is
                    # unknown (a live tree, a development pin, a source-uri
                    # alias or a keyless pin), or is this namespace, so the
                    # lookup could resolve to it: it fails, and the failure
                    # is reported.  Nothing is served from an unreadable
                    # record, whatever the policy.
                    logger.error(
                        "cannot read the release record of catalogue %s pinned "
                        "by space %s, which namespace %r could resolve to: %s",
                        entry.key or entry.uri,
                        self.resolver.space_name or "(unnamed)",
                        namespace,
                        exc,
                    )
                    raise
                if serves:
                    candidates.append(entry)
            if not candidates:
                raise CatalogueError(
                    namespace,
                    f"space {self.resolver.space_name or '(unnamed)'} has no catalogue {namespace!r}",
                    "",
                    "",
                )
            # A mapping in force, a recipe pin's commit or the single
            # candidate picks the entry; several candidates with neither
            # keep the part-1 refusal (inside _pick_namespace_candidate).
            entry, _pin, mapping_target, mapping_origin = (
                self._pick_namespace_candidate(namespace, candidates)
            )
            opened = self._open(entry)
            if mapping_target is not None and opened.errors:
                # A mapping (or the commit disambiguation) must not choose a
                # catalogue that only verified under ``warn``.
                raise CatalogueError(
                    namespace,
                    f"namespace {namespace!r} resolves to catalogue "
                    f"{entry.key or entry.uri!r}, which is only accepted under "
                    f"policy warn: {'; '.join(opened.errors)}",
                    entry.version,
                    entry.commit,
                )
            step = opened.find_step(name, major)
            if step is not None:
                return CatalogueHit(
                    opened,
                    step,
                    namespace=namespace,
                    mapping_target=mapping_target,
                    mapping_origin=mapping_origin,
                )
            majors = opened.majors(name)
            if majors:
                raise CatalogueError(
                    entry.key or entry.uri,
                    f"step {name} has no major {major}; available: "
                    + ", ".join(f"{entry.key or entry.uri}: {m}" for m in majors),
                    entry.version,
                    entry.commit,
                )
            return None

        # No namespace given - search all entries in order (original behavior).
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
                known_majors[entry.key or entry.uri] = majors
                holder = holder or entry
        if holder is not None:
            raise CatalogueError(
                holder.key or holder.uri,
                f"step {name} has no major {major}; available: "
                + ", ".join(f"{c}: {m}" for c, m in known_majors.items()),
                holder.version,
                holder.commit,
            )
        return None
