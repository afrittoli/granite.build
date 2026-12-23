#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Channel indexes: the signed list of steps a channel distributes.

A channel replaces a catalogue as the unit of distribution: it is a signed
index, maintained by channel maintainers outside any deployed system, that
lists repositories and the step versions it distributes.  The channel name
is the namespace of every step in its repositories; a repository belongs to
one channel.

The index is a ``channel.yaml`` at the channel repo's root::

    channel: acme
    repositories:
      - uri: https://github.com/acme/eval-steps.git
        signer: <public key fingerprint that signs this repo's step releases>
        records: <URI of the step release records location>   # optional
        distributions:                        # optional, in order
          - type: oci
            base: https://registry.acme.io/acme
          - type: pypi
            base: https://index.acme.io/simple
        steps:
          eval/score:
            versions: ["2.3.0", "2.4.1"]     # exact list, or
          eval/judge:
            range: ">=1.2,<2"                # a range; one of the two
            withdrawn: ["1.3.0"]             # optional

A repository's ``distributions`` name the OCI registry and Python package
index copies of its step releases, tried in order when git cannot be reached
(see :mod:`gbcommon.catalogue.distribution` for the naming rule).  Signing
covers the canonical JSON form of the parsed index, so a reformatted
``channel.yaml`` that parses the same still verifies.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

import yaml

from gbcommon.catalogue.signing import FINGERPRINT_RE, sign_blob, verify_blob
from gbcommon.catalogue.source import same_source
from gbcommon.catalogue.steprelease import parse_version

CHANNEL_INDEX_SCHEMA = "gb-channel-index/v1"

_CHANNEL_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_STEP_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")
# No leading zeros in a part: a version has exactly one spelling, so no
# "01.2.3" alias of "1.2.3" can exist.
_SEMVER_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
# A range clause: an operator followed by a version with 1 to 3 numeric
# parts (``<2``, ``>=1.2``, ``==1.2.3``); a partial version is padded with
# zeros when compared (``<2`` is ``<2.0.0``).
_RANGE_CLAUSE_RE = re.compile(
    r"(>=|<=|==|>|<)\s*((0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*)){0,2})"
)

# The schemes a repository's ``records`` URI may use: the human-facing forms
# of the transports the server's fetch layer policy knows (it prefixes them
# with ``git+`` and applies its own rules, plain-HTTP git staying
# loopback-only).  The native ``git://`` protocol has no transport the policy
# allows, so it is refused here rather than at every fetch.  The URI is
# signed by the channel key, but it is the one URL-shaped field a signer can
# point anywhere, so it is validated like any other URI the server fetches.
_RECORDS_SCHEMES = frozenset({"https", "http", "ssh", "file"})

_INDEX_KEYS = frozenset({"schema", "channel", "repositories"})
_REPO_KEYS = frozenset({"uri", "signer", "records", "distributions", "steps"})
_STEP_KEYS = frozenset({"versions", "range", "withdrawn"})
_DISTRIBUTION_KEYS = frozenset({"type", "base"})
_DISTRIBUTION_TYPES = frozenset({"oci", "pypi"})

_RANGE_OPS = {
    ">=": lambda a, b: a >= b,
    ">": lambda a, b: a > b,
    "<=": lambda a, b: a <= b,
    "<": lambda a, b: a < b,
    "==": lambda a, b: a == b,
}


class ChannelError(ValueError):
    """Raised when a channel index cannot be parsed or verified."""


def _is_step_name(name: str) -> bool:
    """Return whether ``name`` is '/'-joined ``[a-z0-9][a-z0-9_-]*`` segments."""
    return bool(name) and all(
        _STEP_SEGMENT_RE.fullmatch(segment) for segment in name.split("/")
    )


def _bound_key(bound: str) -> "tuple[int, int, int]":
    """Pad a partial range bound (``2``, ``1.2``) to a comparable triple."""
    parts = [int(part) for part in bound.split(".")]
    parts += [0] * (3 - len(parts))
    return (parts[0], parts[1], parts[2])


class VersionRange:
    """A comma-separated conjunction of ``>=, >, <=, <, ==`` clauses over semver.

    Attributes:
        clauses: The ``(operator, version)`` pairs, in the order written.
    """

    def __init__(self, text: str):
        """Parse a range such as ``">=1.2,<2"``.

        Args:
            text: The range syntax: comma-separated clauses, each an operator
                (``>=``, ``>``, ``<=``, ``<`` or ``==``) followed by a version
                of one to three numeric parts; a partial version is padded
                with zeros (``<2`` is ``<2.0.0``).

        Raises:
            ChannelError: If ``text`` is not a valid range.
        """
        if not isinstance(text, str) or not text.strip():
            raise ChannelError(f"range must be a non-empty string: {text!r}")
        clauses: list[tuple[str, str]] = []
        for part in text.split(","):
            clause = part.strip()
            if not clause:
                raise ChannelError(f"range has an empty clause: {text!r}")
            match = _RANGE_CLAUSE_RE.fullmatch(clause)
            if not match:
                raise ChannelError(
                    f"invalid range clause {clause!r}: must be one of "
                    ">=, >, <=, <, == followed by a version of 1 to 3 "
                    "numeric parts"
                )
            clauses.append((match.group(1), match.group(2)))
        self.clauses: tuple[tuple[str, str], ...] = tuple(clauses)

    def matches(self, version: str) -> bool:
        """Return whether ``version`` satisfies every clause of the range.

        Args:
            version: A ``MAJOR.MINOR.PATCH`` version.

        Returns:
            Whether the version is in the range.

        Raises:
            ChannelError: If ``version`` is not ``MAJOR.MINOR.PATCH``.
        """
        try:
            parsed = parse_version(version)
            return all(
                _RANGE_OPS[operator](parsed, _bound_key(bound))
                for operator, bound in self.clauses
            )
        except ValueError as exc:
            raise ChannelError(str(exc)) from exc

    def __str__(self) -> str:
        return ",".join(f"{op}{version}" for op, version in self.clauses)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, VersionRange) and other.clauses == self.clauses

    def __hash__(self) -> int:
        return hash(self.clauses)


@dataclass(frozen=True)
class ChannelStep:
    """The versions of one step a channel distributes from one repository.

    Attributes:
        versions: The exact versions distributed; empty when ``range`` is set.
        range: A :class:`VersionRange` syntax string, empty when ``versions``
            is set.  Exactly one of the two is set.
        withdrawn: Versions listed elsewhere in the entry but not distributed.
    """

    versions: tuple[str, ...] = ()
    range: str = ""
    withdrawn: tuple[str, ...] = ()

    def matches(self, version: str) -> bool:
        """Return whether the entry distributes ``version``.

        A ``versions`` entry distributes exactly the listed versions; a
        ``range`` entry distributes every version in the range.  A withdrawn
        version is never distributed.  Versions compare numerically, so an
        alias spelling of a listed or withdrawn version (were one to reach
        a directly-constructed entry) can neither resurrect a withdrawn
        version nor smuggle in an unlisted one.

        Raises:
            ChannelError: If ``version``, or a version the entry lists, is
                not ``MAJOR.MINOR.PATCH``.
        """
        try:
            candidate = parse_version(version)
            withdrawn = [parse_version(each) for each in self.withdrawn]
            listed = [parse_version(each) for each in self.versions]
        except ValueError as exc:
            raise ChannelError(str(exc)) from exc
        if candidate in withdrawn:
            return False
        if self.range:
            return VersionRange(self.range).matches(version)
        return candidate in listed


@dataclass(frozen=True)
class ChannelDistribution:
    """One place besides git where a repository's step releases are published.

    Attributes:
        type: ``"oci"`` (an OCI registry) or ``"pypi"`` (a Python package
            index).
        base: The location's base URI: an OCI registry base URL whose path
            prefixes the repository (``https://registry.acme.io/acme``), or
            the base URL of a PEP 503 simple index
            (``https://index.acme.io/simple``).
    """

    type: str
    base: str


@dataclass(frozen=True)
class ChannelRepository:
    """One repository a channel distributes steps from.

    Attributes:
        uri: The repository URI.
        signer: The fingerprint of the public key that signs this repo's
            step releases.
        records: The URI of the step release records location (an https,
            http, ssh or file URI, without whitespace or backslashes; the
            server fetches it through the matching ``git+`` transport);
            empty means the repository itself.
        distributions: The OCI and PyPI locations the repository's step
            releases are also published to, in the order a server tries
            them when git cannot be reached.
        steps: The steps distributed from this repository, by name.
    """

    uri: str
    signer: str
    records: str = ""
    distributions: tuple[ChannelDistribution, ...] = ()
    steps: Mapping[str, ChannelStep] = field(default_factory=dict)


@dataclass(frozen=True)
class ChannelIndex:
    """A parsed channel index.

    Attributes:
        channel: The channel name, the namespace of every step it
            distributes.
        repositories: The repositories, in file order.
    """

    channel: str
    repositories: tuple[ChannelRepository, ...]

    def to_canonical_json(self) -> bytes:
        """Return the canonical JSON encoding of this index.

        Keys are sorted, separators are compact, steps are ordered by name
        and the ``schema`` tag is included, so the bytes depend only on the
        index's content.

        Returns:
            The UTF-8 encoded canonical JSON.
        """
        repositories: list[dict[str, Any]] = []
        for repo in self.repositories:
            entry: dict[str, Any] = {"uri": repo.uri, "signer": repo.signer}
            if repo.records:
                entry["records"] = repo.records
            if repo.distributions:
                entry["distributions"] = [
                    {"type": one.type, "base": one.base} for one in repo.distributions
                ]
            # Steps as a name -> spec mapping, in the same shape the YAML
            # parser accepts, so from_json can round-trip the canonical form.
            steps: dict[str, Any] = {}
            for name in sorted(repo.steps):
                step = repo.steps[name]
                item: dict[str, Any] = {}
                if step.range:
                    item["range"] = step.range
                else:
                    item["versions"] = list(step.versions)
                if step.withdrawn:
                    item["withdrawn"] = list(step.withdrawn)
                steps[name] = item
            entry["steps"] = steps
            repositories.append(entry)
        obj = {
            "schema": CHANNEL_INDEX_SCHEMA,
            "channel": self.channel,
            "repositories": repositories,
        }
        return json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")

    @classmethod
    def from_json(cls, data: bytes) -> ChannelIndex:
        """Parse and validate a channel index from its JSON encoding.

        Args:
            data: The UTF-8 encoded JSON index.

        Returns:
            The validated index.

        Raises:
            ChannelError: If the bytes are not valid JSON or any field does
                not follow the channel index format.
        """
        try:
            text = bytes(data).decode("utf-8")
        except (TypeError, UnicodeDecodeError) as exc:
            raise ChannelError(f"channel index is not valid UTF-8: {exc}") from exc
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise ChannelError(f"channel index is not valid JSON: {exc}") from exc
        return _parse_index(obj, "channel index")

    def step(self, name: str) -> tuple[ChannelRepository, ChannelStep]:
        """Return the repository and entry that distribute ``name``.

        Args:
            name: The step name.

        Returns:
            ``(repository, step)``.

        Raises:
            KeyError: If no repository of the channel distributes the step.
        """
        for repo in self.repositories:
            if name in repo.steps:
                return repo, repo.steps[name]
        raise KeyError(f"step not found in channel {self.channel!r}: {name}")


def _fail(source: str, field: str, message: str) -> None:
    """Raise a :class:`ChannelError` naming the source and the field."""
    where = f"{source}: {field}" if field else source
    raise ChannelError(f"{where}: {message}")


def _check_records(records: str, where: str) -> None:
    """Validate a repository's ``records`` URI.

    Refuses whitespace, backslashes and control characters (which a fetcher
    could read as another host or path), and any scheme a catalogue source
    may not use either.

    Args:
        records: The non-empty URI to check.
        where: The entry's location, for error messages.

    Raises:
        ChannelError: If ``records`` is not a URI of an allowed scheme.
    """
    if any(char.isspace() or char == "\\" or ord(char) < 0x20 for char in records):
        _fail(where, "records", "must not hold whitespace or backslashes")
    scheme, separator, _rest = records.partition("://")
    if not separator:
        _fail(where, "records", "must be a URI with a scheme, e.g. https://")
    if scheme.lower() not in _RECORDS_SCHEMES:
        _fail(
            where,
            "records",
            f"unsupported scheme {scheme!r}: must be one of "
            + ", ".join(sorted(_RECORDS_SCHEMES)),
        )


def _check_distribution_base(base: str, where: str, index: int) -> None:
    """Validate one distribution's ``base`` URI.

    The base names a host a server fetches releases from, so it is validated
    like any other fetched URI: no whitespace, backslashes, control
    characters or user information (which a fetcher could read as another
    host), no query or fragment, and an http(s) scheme.  Plain HTTP off
    localhost is refused at fetch time by the transport layer
    (:func:`gbcommon.catalogue.distribution._validate_url`), like every
    other fetch.

    Args:
        base: The non-empty URI to check.
        where: The entry's location, for error messages.
        index: The distribution's position, for error messages.

    Raises:
        ChannelError: If ``base`` is not an http(s) URI naming a host.
    """
    field = f"distributions[{index}].base"
    if any(char.isspace() or char == "\\" or ord(char) < 0x20 for char in base):
        _fail(where, field, "must not hold whitespace or backslashes")
    try:
        parts = urlsplit(base)
        host = parts.hostname
    except ValueError as exc:
        _fail(where, field, f"invalid URI: {exc}")
    if parts.scheme.lower() not in ("http", "https"):
        _fail(
            where,
            field,
            f"unsupported scheme {parts.scheme!r}: must be http or https",
        )
    if not host:
        _fail(where, field, "must name a host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        _fail(where, field, "must not hold user information")
    if parts.query or parts.fragment:
        _fail(where, field, "must not have a query or fragment")


def _parse_distributions(value: Any, where: str) -> tuple[ChannelDistribution, ...]:
    """Validate a repository's ``distributions`` list.

    Args:
        value: The parsed ``distributions`` value (None when absent).
        where: The entry's location, for error messages.

    Returns:
        The distributions, in file order; ``()`` when absent.

    Raises:
        ChannelError: If the list is not a list of ``{type, base}`` mappings
            with a known type and a valid base URI, or names the same
            location twice.
    """
    if value is None:
        return ()
    if not isinstance(value, list):
        _fail(where, "distributions", "must be a list of {type, base} mappings")
    parsed: list[ChannelDistribution] = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            _fail(where, f"distributions[{index}]", "expected a mapping")
        unknown = set(item) - _DISTRIBUTION_KEYS
        if unknown:
            _fail(where, f"distributions[{index}].{sorted(unknown)[0]}", "unknown key")
        if set(item) != _DISTRIBUTION_KEYS:
            _fail(
                where,
                f"distributions[{index}]",
                "must hold exactly a type and a base",
            )
        kind = item["type"]
        if not isinstance(kind, str) or kind not in _DISTRIBUTION_TYPES:
            _fail(
                where,
                f"distributions[{index}].type",
                f"must be one of {', '.join(sorted(_DISTRIBUTION_TYPES))}: {kind!r}",
            )
        base = item["base"]
        if not isinstance(base, str) or not base:
            _fail(
                where,
                f"distributions[{index}].base",
                "must be a non-empty string",
            )
        _check_distribution_base(base, where, index)
        if (kind, base) in seen:
            _fail(
                where,
                f"distributions[{index}]",
                f"{kind} location {base!r} is already listed",
            )
        seen.add((kind, base))
        parsed.append(ChannelDistribution(type=kind, base=base))
    return tuple(parsed)


def step_distribution_path(step: str) -> str:
    """Return a step's path with dashes, the distribution name component.

    ``eval/score`` becomes ``eval-score``, so the OCI repository of the step
    in a base is ``<base-path>/eval-score`` and the PyPI package in a channel
    is ``<channel>-eval-score``.

    Raises:
        ChannelError: If ``step`` is not a step name.
    """
    if not _is_step_name(step):
        raise ChannelError(
            f"step name must be '/'-joined segments of [a-z0-9][a-z0-9_-]*: {step!r}"
        )
    return step.replace("/", "-")


def oci_distribution_target(
    distribution: ChannelDistribution, step: str, version: str
) -> "tuple[str, str, str]":
    """The ``(registry, repository, tag)`` of a step release in an OCI base.

    The naming rule: ``<base>/<step-path-with-dashes>:<version>``.  The
    base's scheme and host name the registry; its path prefixes the
    repository path, so ``https://registry.acme.io/acme`` serves ``eval/score``
    ``2.3.0`` as registry ``https://registry.acme.io``, repository
    ``acme/eval-score``, tag ``2.3.0``.

    Raises:
        ChannelError: If ``step`` or ``version`` is malformed, or the base
            names no repository prefix.
    """
    path = step_distribution_path(step)
    if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
        raise ChannelError(f"version must be MAJOR.MINOR.PATCH: {version!r}")
    parts = urlsplit(distribution.base)
    netloc = parts.netloc
    prefix = parts.path.strip("/")
    if prefix:
        # A step name's segments are [a-z0-9][a-z0-9_-]*, valid OCI
        # repository segments; the base's prefix is checked by the transport
        # when the repository path is built.
        repository = f"{prefix}/{path}"
    else:
        repository = path
    return f"{parts.scheme}://{netloc}", repository, version


def pypi_distribution_package(channel: str, step: str) -> str:
    """The PyPI package name of a step release: ``<channel>-<step-dashes>``.

    Raises:
        ChannelError: If ``channel`` or ``step`` is malformed.
    """
    if not isinstance(channel, str) or not _CHANNEL_NAME_RE.fullmatch(channel):
        raise ChannelError(f"channel name must match [a-z0-9][a-z0-9-]*: {channel!r}")
    return f"{channel}-{step_distribution_path(step)}"


def channel_index_package(channel: str) -> str:
    """The PyPI package name of a channel's signed index: ``gb-channel-<name>``.

    Raises:
        ChannelError: If ``channel`` is not a channel name.
    """
    if not isinstance(channel, str) or not _CHANNEL_NAME_RE.fullmatch(channel):
        raise ChannelError(f"channel name must match [a-z0-9][a-z0-9-]*: {channel!r}")
    return f"gb-channel-{channel}"


def _parse_index(data: Any, source: str) -> ChannelIndex:
    """Validate a parsed channel index mapping.

    Args:
        data: The parsed mapping (from YAML or JSON).
        source: The name of the source, used in error messages.

    Returns:
        The validated index.

    Raises:
        ChannelError: If ``data`` does not follow the channel index format.
    """
    if not isinstance(data, dict):
        _fail(source, "channel", "expected a mapping")
    unknown = set(data) - _INDEX_KEYS
    if unknown:
        _fail(source, sorted(unknown, key=str)[0], "unknown key")
    if "schema" in data and data["schema"] != CHANNEL_INDEX_SCHEMA:
        _fail(source, "schema", f"must be {CHANNEL_INDEX_SCHEMA!r}")
    if "channel" not in data:
        _fail(source, "channel", "missing")
    channel = data["channel"]
    if not isinstance(channel, str) or not _CHANNEL_NAME_RE.fullmatch(channel):
        _fail(source, "channel", "must match [a-z0-9][a-z0-9-]*")
    if "repositories" not in data:
        _fail(source, "repositories", "missing")
    repositories_value = data["repositories"]
    if not isinstance(repositories_value, list):
        _fail(source, "repositories", "must be a list")
    repositories: list[ChannelRepository] = []
    seen_uris: list[str] = []
    seen_steps: dict[str, str] = {}
    seen_distributions: dict[str, str] = {}
    for index, value in enumerate(repositories_value):
        where = f"{source}: repositories[{index}]"
        repositories.append(
            _parse_repository(value, where, seen_uris, seen_steps, seen_distributions)
        )
    return ChannelIndex(channel=channel, repositories=tuple(repositories))


def _parse_repository(
    value: Any,
    where: str,
    seen_uris: list[str],
    seen_steps: dict[str, str],
    seen_distributions: dict[str, str],
) -> ChannelRepository:
    """Validate one ``repositories`` entry.

    Args:
        value: The parsed entry.
        where: The entry's location, for error messages.
        seen_uris: URIs of the repositories already parsed; a duplicate is
            refused.
        seen_steps: Step names already distributed by another repository,
            filled in by this parse; a duplicate across the channel is
            refused.
        seen_distributions: Distribution name components already used by
            another step in the channel, filled in by this parse; a
            collision between two step names is refused.

    Returns:
        The validated repository.

    Raises:
        ChannelError: If the entry does not follow the format.
    """
    if not isinstance(value, dict):
        _fail(where, "", "expected a mapping")
    unknown = set(value) - _REPO_KEYS
    if unknown:
        _fail(where, sorted(unknown, key=str)[0], "unknown key")
    if "uri" not in value:
        _fail(where, "uri", "missing")
    uri = value["uri"]
    if not isinstance(uri, str) or not uri.strip():
        _fail(where, "uri", "must be a non-empty string")
    for seen in seen_uris:
        if uri == seen or same_source(uri, seen):
            _fail(where, "uri", f"{uri!r} is already listed in this channel")
    seen_uris.append(uri)
    if "signer" not in value:
        _fail(where, "signer", "missing")
    signer = value["signer"]
    if not isinstance(signer, str) or not FINGERPRINT_RE.fullmatch(signer):
        _fail(
            where,
            "signer",
            "must be a public key fingerprint (64 lowercase hex characters)",
        )
    records = value.get("records", "")
    if records is None:
        records = ""
    if not isinstance(records, str):
        _fail(where, "records", "must be a string")
    if records:
        _check_records(records, where)
    distributions = _parse_distributions(value.get("distributions"), where)
    steps_value = value.get("steps")
    if steps_value is None:
        steps_value = {}
    if not isinstance(steps_value, dict):
        _fail(where, "steps", "must be a mapping of step name to spec")
    steps: dict[str, ChannelStep] = {}
    for name, spec in steps_value.items():
        if not isinstance(name, str) or not _is_step_name(name):
            _fail(
                where,
                "steps",
                f"step name must be '/'-joined segments of [a-z0-9][a-z0-9_-]*: "
                f"{name!r}",
            )
        steps[name] = _parse_step(spec, f"{where}.steps.{name}")
        if name in seen_steps:
            _fail(
                where,
                f"steps.{name}",
                f"step {name!r} is already distributed from {seen_steps[name]!r}",
            )
        seen_steps[name] = uri
        component = step_distribution_path(name)
        other = seen_distributions.get(component)
        if other is not None and other != name:
            _fail(
                where,
                f"steps.{name}",
                f"distribution name {component!r} collides with step {other!r}",
            )
        seen_distributions[component] = name
    return ChannelRepository(
        uri=uri,
        signer=signer,
        records=records,
        distributions=distributions,
        steps=steps,
    )


def _parse_step(value: Any, where: str) -> ChannelStep:
    """Validate one step spec of a repository's ``steps`` mapping.

    Args:
        value: The parsed spec.
        where: The spec's location, for error messages.

    Returns:
        The validated step entry.

    Raises:
        ChannelError: If the spec does not follow the format.
    """
    if not isinstance(value, dict):
        _fail(where, "", "expected a mapping")
    unknown = set(value) - _STEP_KEYS
    if unknown:
        _fail(where, sorted(unknown, key=str)[0], "unknown key")
    has_versions, has_range = "versions" in value, "range" in value
    if has_versions and has_range:
        _fail(where, "versions/range", "give exactly one of versions or range")
    if not has_versions and not has_range:
        _fail(where, "versions/range", "one of versions or range is required")
    versions: tuple[str, ...] = ()
    range_text = ""
    if has_versions:
        versions_value = value["versions"]
        if not isinstance(versions_value, list) or not versions_value:
            _fail(where, "versions", "must be a non-empty list of versions")
        for version in versions_value:
            if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
                _fail(
                    where,
                    "versions",
                    f"must be MAJOR.MINOR.PATCH versions: {version!r}",
                )
        versions = tuple(versions_value)
    else:
        range_text = value["range"]
        if not isinstance(range_text, str):
            _fail(where, "range", "must be a string")
        try:
            VersionRange(range_text)
        except ChannelError as exc:
            _fail(where, "range", str(exc))
    withdrawn_value = value.get("withdrawn", [])
    if withdrawn_value is None:
        withdrawn_value = []
    if not isinstance(withdrawn_value, list):
        _fail(where, "withdrawn", "must be a list of versions")
    for version in withdrawn_value:
        if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
            _fail(
                where,
                "withdrawn",
                f"must be MAJOR.MINOR.PATCH versions: {version!r}",
            )
    return ChannelStep(
        versions=versions, range=range_text, withdrawn=tuple(withdrawn_value)
    )


def parse_channel_index(data: Any, source: str = "channel.yaml") -> ChannelIndex:
    """Parse and validate a channel index mapping.

    Args:
        data: The parsed channel.yaml mapping.
        source: The name of the source file, used in error messages.

    Returns:
        The validated index.

    Raises:
        ChannelError: If ``data`` does not follow the channel index format.
    """
    return _parse_index(data, source)


def load_channel_index(root: Path) -> ChannelIndex:
    """Load and validate the ``channel.yaml`` at ``root``.

    Args:
        root: The channel repo root directory.

    Returns:
        The parsed index.

    Raises:
        ChannelError: If the file is missing, is not valid YAML, or does not
            follow the channel index format.
    """
    path = Path(root) / "channel.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ChannelError(f"{path}: cannot read channel index: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ChannelError(f"{path}: invalid YAML: {exc}") from exc
    return _parse_index(data, str(path))


def sign_channel_index(index: ChannelIndex, private_key_pem: bytes) -> str:
    """Sign a channel index's canonical JSON.

    Args:
        index: The index to sign.
        private_key_pem: The PEM encoded PKCS#8 ECDSA P-256 private key.

    Returns:
        The base64 encoded signature.

    Raises:
        SignatureError: If the key cannot be loaded or is not ECDSA P-256.
    """
    return sign_blob(index.to_canonical_json(), private_key_pem)


def verify_channel_index(
    index: ChannelIndex, signature_b64: str, public_key_pem: bytes
) -> None:
    """Verify a channel index signature.

    Args:
        index: The parsed index whose canonical JSON was signed.
        signature_b64: The base64 encoded signature.
        public_key_pem: The PEM encoded SubjectPublicKeyInfo public key.

    Raises:
        SignatureError: On any failure: malformed base64, malformed key, a
            key of the wrong type, or a signature that does not verify.
    """
    verify_blob(index.to_canonical_json(), signature_b64, public_key_pem)
