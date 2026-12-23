#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The ``accepted_channels:`` server setting, and a space's ``channels:``.

A *channel* is a repository a catalogue comes through, signed with keys the
server configures.  The deployment's ``accepted_channels:`` list (YAML only)
names every channel the server accepts, the public key fingerprints allowed
to sign its ``channel.yaml``, and the gate that decides how its new versions
are admitted on refresh.  Every entry must pin its signer: a channel
accepted without a pinned signer public key fingerprint is refused, unless
the server is a development one (see
:func:`gbserver.catalogue.step_sources.is_development_deployment`), where it
is accepted with a warning and its index verifies against the keys its own
repository carries.  A space subscribes to accepted channels with a
``channels:`` list of its space.yaml::

    accepted_channels:
      - name: acme                      # channel namespace
        uri: git+https://github.com/acme/channel.git
        keys: [<public key fingerprint>, ...]
        gate:
          auto_admit: ">=2,<3"          # versions in range admitted on refresh
          manual_approval: false        # versions outside the range wait
          checks: [trivy, licence]      # required checks (stub registry)
          hold_majors: true             # a new major is never auto-admitted

    channels:                           # a space.yaml
      - name: acme
        schedule: "0 6 * * *"
        narrow:
          steps: [train, evaluate]
          caps:
            train: "<3"
"""

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Literal, Optional, Tuple

from gbcommon.catalogue.mappings import RESERVED_CATALOGUE_NAME
from gbcommon.catalogue.signing import FINGERPRINT_RE
from gbserver.catalogue.semver_range import Range
from gbserver.catalogue.semver_range import parse as parse_range
from gbserver.catalogue.semver_range import parse_version
from gbserver.catalogue.settings import catalogue_settings
from gbserver.catalogue.step_sources import is_development_deployment
from gbserver.utils.logger import get_logger

logger = get_logger(__name__)

#: The URI of the project channel: the only channel that may be configured
#: under the reserved ``gb`` name.  A placeholder until the channel exists.
PROJECT_CHANNEL_URI = "https://github.com/ibm-granite/granite-build.git"

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")

#: A mirror ``from`` prefix that names a bare host — ``scheme://host`` or
#: ``scheme://host:port``, no path.  A value may continue such a prefix
#: with a port or a path, but with nothing else: ``https://registry.acme.io``
#: must not match ``https://registry.acme.io.evil.example``.
_BARE_HOST_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^/]+")

#: The fields an ``accepted_channels:`` entry may have.
_ENTRY_FIELDS = frozenset({"name", "uri", "keys", "gate"})
#: The fields a ``gate:`` may have.
_GATE_FIELDS = frozenset({"auto_admit", "manual_approval", "checks", "hold_majors"})
#: The fields a ``channels:`` entry of a space.yaml may have.
_SUBSCRIPTION_FIELDS = frozenset({"name", "schedule", "narrow"})
#: The fields a ``narrow:`` may have.
_NARROW_FIELDS = frozenset({"steps", "caps"})
#: The fields a ``channel_mirrors:`` entry may have.
_MIRROR_FIELDS = frozenset({"from", "to"})

#: What :func:`admit_decision` may decide about a new channel version.
AdmitDecision = Literal["admit", "pending", "reject"]


@dataclass(frozen=True)
class ChannelGate:
    """How new versions of a channel are admitted on refresh.

    Attributes:
        auto_admit: The range of versions admitted automatically; None when
            the channel has no range, so every new version waits for an
            approval or is rejected.
        manual_approval: Whether a version the range does not admit waits
            for an approval instead of being rejected.
        checks: Names of the checks a version must pass before it is
            admitted (a stub registry for now).
        hold_majors: Whether a version whose major is greater than every
            admitted major is never admitted automatically; with nothing
            admitted yet, the baseline is the major of ``auto_admit``'s
            lower bound.
    """

    auto_admit: Optional[Range] = None
    manual_approval: bool = False
    checks: Tuple[str, ...] = ()
    hold_majors: bool = True


@dataclass(frozen=True)
class AcceptedChannel:
    """One channel this server accepts catalogues from.

    Attributes:
        name: The channel's namespace.
        uri: The channel repository's URI.
        keys: Fingerprints of the public keys allowed to sign the channel's
            ``channel.yaml`` — the pinned signer.  Empty only on a
            development server, which accepts the channel with a warning
            and verifies its index against the keys its repository carries.
        gate: How the channel's new versions are admitted.
    """

    name: str
    uri: str
    keys: Tuple[str, ...]
    gate: ChannelGate = field(default_factory=ChannelGate)


@dataclass(frozen=True)
class Narrow:
    """The steps of a channel a space subscribes to, and their version caps.

    Attributes:
        steps: The step names subscribed to; empty for every step.
        caps: A step's version range cap; a resolution above the cap is
            refused, whatever the gate admitted.
    """

    steps: Tuple[str, ...] = ()
    caps: Dict[str, Range] = field(default_factory=dict)


@dataclass(frozen=True)
class SpaceChannel:
    """One channel of a space.yaml ``channels:`` list.

    Attributes:
        name: The accepted channel's name.
        schedule: When the channel is refreshed (a cron expression the
            server reads elsewhere); empty when unset.
        narrow: The steps subscribed to, and their version caps; None when
            the subscription takes the whole channel.
    """

    name: str
    schedule: str = ""
    narrow: Optional[Narrow] = None


@dataclass(frozen=True)
class ChannelMirror:
    """One ``channel_mirrors:`` rule: serve a location from inside first.

    Attributes:
        source: The prefix a git URI or a distribution base must start with,
            at a boundary: the value ends there, or continues it with ``/``
            (a path segment) — or, when the prefix names a bare host, with
            ``:`` (a port) or ``/``.  A ``from`` of
            ``https://github.com/acme`` therefore rewrites
            ``https://github.com/acme/channel.git`` but not
            ``https://github.com/acme-tools/x.git``.
        target: The prefix it is rewritten to.
    """

    source: str
    target: str


def admit_decision(
    gate: ChannelGate, version: str, previous_admitted: List[str]
) -> AdmitDecision:
    """Decide how a gate treats a new ``version`` of its channel.

    A version inside ``auto_admit`` is admitted, unless ``hold_majors`` holds
    it back: its major is greater than every previously admitted major.
    With nothing admitted yet, the baseline is the major of the range's
    lower bound (``auto_admit: ">=2,<3"`` holds everything above major 2),
    so a channel cannot be initialised at an arbitrary high major.  A
    version the range does not admit (or holds back) waits for an approval
    when ``manual_approval`` is set, else it is rejected.  A version the
    range admits but whose gate names required checks is ``pending``: the
    caller runs the checks and admits the version when they pass.

    Args:
        gate: The channel's gate.
        version: The new version, one to three dot-separated numbers.
        previous_admitted: The channel's versions already admitted.

    Returns:
        ``"admit"``, ``"pending"`` or ``"reject"``.

    Raises:
        ValueError: If ``version`` or an admitted version is not one to
            three dot-separated numbers.
    """
    parsed = parse_version(version)
    in_range = gate.auto_admit is not None and gate.auto_admit.matches(version)
    held = False
    if gate.hold_majors:
        if previous_admitted:
            held = parsed[0] > max(
                parse_version(admitted)[0] for admitted in previous_admitted
            )
        elif gate.auto_admit is not None:
            # Nothing admitted yet: hold against the range's own floor, so
            # the channel's first admitted major is one the range names.
            held = parsed[0] > gate.auto_admit.baseline_major
    if in_range and not held:
        # The checks are reported separately: the caller runs them.
        return "pending" if gate.checks else "admit"
    return "pending" if gate.manual_approval else "reject"


def parse_accepted_channels(
    raw: Optional[List[Any]], development: Optional[bool] = None
) -> List[AcceptedChannel]:
    """Validate the ``accepted_channels:`` list of a deployment config.

    Args:
        raw: The list as loaded from YAML (None when absent).
        development: Whether the server accepting the channels is a
            development one; None (the default) reads it from the settings
            in force (:func:`is_development_deployment`).  An entry without
            a pinned signer — an empty or absent ``keys`` list — is refused
            on a production server and accepted, with a warning logged, on
            a development one.

    Returns:
        The accepted channels, in order.

    Raises:
        ValueError: If the list is not a list, an entry is not a mapping or
            holds an unknown field, or an entry breaks one of the rules:
            names are channel namespaces and unique, URIs unique, the
            reserved ``gb`` name only names the project channel, keys are
            public key fingerprints (64 lowercase hex characters), and
            every channel pins at least one signer fingerprint unless the
            server is a development one.  Every message names the entry
            and the field.
    """
    if development is None:
        development = is_development_deployment()
    channels: List[AcceptedChannel] = []
    names: Dict[str, str] = {}
    uris: Dict[str, str] = {}
    for index, item in enumerate(_entries(raw, "accepted_channels")):
        where = f"accepted_channels entry {_label(item, index)!r}"
        _check_mapping(item, where)
        _check_fields(item, _ENTRY_FIELDS, where)
        name = _check_name(item.get("name"), where)
        keys = _check_keys(item.get("keys"), where)
        uri = _check_uri(item.get("uri"), where)
        if name in names:
            raise ValueError(
                f"{where}: name: duplicate channel name {name!r} "
                f"(already configured with uri {names[name]!r})"
            )
        if uri in uris:
            raise ValueError(
                f"{where}: uri: duplicate channel uri {uri!r} "
                f"(already configured as {uris[uri]!r})"
            )
        if name == RESERVED_CATALOGUE_NAME and uri != PROJECT_CHANNEL_URI:
            raise ValueError(
                f"{where}: name: the channel name {name!r} is reserved for "
                f"the project channel; configure it with uri "
                f"{PROJECT_CHANNEL_URI!r}, or not at all"
            )
        gate = _check_gate(item.get("gate"), where)
        if not keys:
            if development:
                logger.warning(
                    "%s: keys: no signer public key or fingerprint is "
                    "pinned; accepted because this is a development server "
                    "(the channel's index verifies against the keys its "
                    "own repository carries)",
                    where,
                )
            else:
                raise ValueError(
                    f"{where}: keys: no signer public key or fingerprint is "
                    "pinned; a production server refuses a channel whose "
                    "signer is not pinned (a development server accepts "
                    "it, with a warning)"
                )
        names[name] = uri
        uris[uri] = name
        channels.append(AcceptedChannel(name=name, uri=uri, keys=keys, gate=gate))
    return channels


def accepted_channels() -> List[AcceptedChannel]:
    """The channels this deployment accepts (the setting, parsed and checked)."""
    return parse_accepted_channels(catalogue_settings().accepted_channels)


def accepted_channels_with_project() -> List[AcceptedChannel]:
    """The accepted channels, with the built-in project channel ``gb``.

    Every consumer that resolves or manages a space's subscriptions reads
    this one list, so a space may subscribe to the project channel whether
    or not the deployment configures it.  A deployment that configures
    ``gb`` itself (to pin its keys or gate) replaces the built-in entry.

    Returns:
        The configured accepted channels, plus :func:`project_channel`
        when no configured entry names ``gb``.
    """
    accepted = accepted_channels()
    if not any(channel.name == RESERVED_CATALOGUE_NAME for channel in accepted):
        accepted = [*accepted, project_channel()]
    return accepted


def parse_channel_mirrors(raw: Optional[List[Any]]) -> List[ChannelMirror]:
    """Validate the ``channel_mirrors:`` list of a deployment config.

    Each entry maps a ``from`` prefix — the start of a git URI, an OCI
    registry base or a PyPI index base — to a ``to`` prefix it is rewritten
    to, so a server behind a firewall can serve the same releases from an
    internal mirror before trying the public location.  A ``from`` prefix
    matches only at a boundary (see :func:`_prefix_matches`), so a prefix
    never captures another repository that merely shares its start.

    Args:
        raw: The list as loaded from YAML (None when absent).

    Returns:
        The rules, in order.

    Raises:
        ValueError: If the list is not a list, an entry is not a mapping or
            holds an unknown field, or a prefix is not a non-empty string
            free of whitespace and backslashes.
    """
    mirrors: List[ChannelMirror] = []
    for index, item in enumerate(_entries(raw, "channel_mirrors")):
        where = f"channel_mirrors entry #{index}"
        _check_mapping(item, where)
        _check_fields(item, _MIRROR_FIELDS, where)
        values = []
        for field in ("from", "to"):
            value = item.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"{where}: {field} must be a non-empty string, got {value!r}"
                )
            if any(c.isspace() or c == "\\" or ord(c) < 0x20 for c in value):
                raise ValueError(
                    f"{where}: {field} must not hold whitespace or backslashes"
                )
            values.append(value)
        # ``https://host/a/`` and ``https://host/a`` name the same prefix.
        values = [v if v.endswith("://") else v.rstrip("/") for v in values]
        mirrors.append(ChannelMirror(source=values[0], target=values[1]))
    return mirrors


def channel_mirrors() -> List[ChannelMirror]:
    """The deployment's mirror rules (the setting, parsed and checked)."""
    return parse_channel_mirrors(catalogue_settings().channel_mirrors)


def _prefix_matches(value: str, source: str) -> bool:
    """Whether ``value`` starts with ``source`` at a boundary.

    The prefix must end the value, or the value must continue it with a
    ``/`` (a path segment boundary); a prefix that names a bare host (no
    path of its own) may also be continued with ``:`` (a port).  Anything
    else — ``https://github.com/acme`` matching
    ``https://github.com/acme-tools/x.git``, say — is not the prefix's
    location and is left alone.
    """
    if not source or not value.startswith(source):
        return False
    remainder = value[len(source) :]
    if not remainder:
        return True
    if _BARE_HOST_RE.fullmatch(source):
        return remainder[0] in (":", "/")
    return remainder[0] == "/"


def _git_prefix(value: str) -> str:
    """The ``git+`` transport prefix of a location, ``""`` when it has none.

    A git location may be written either way — the pip-style ``git+``
    form the fetch layer speaks, or the plain human-facing form — and the
    two spellings name the same repository, so mirror rules match them
    the same (see :func:`mirror_candidates`).
    """
    return value[:4] if value[:4].lower() == "git+" else ""


def mirror_candidates(value: str, mirrors: List[ChannelMirror]) -> List[str]:
    """The locations to try for ``value``: every mirror rewrite, then itself.

    A git location matches a rule in its ``git+`` transport form exactly
    as in its plain form: the prefix is normalised away on both sides
    before matching, and a rewrite keeps the value's own ``git+`` prefix
    (a ``to`` target that already carries one is used as written).  An
    OCI or PyPI base never carries the prefix and matches as written.

    Args:
        value: A git URI, a distribution base or a channel index location.
        mirrors: The deployment's mirror rules.

    Returns:
        The rewritten locations whose rule ``value`` matches at a boundary
        (see :func:`_prefix_matches`), in rule order, followed by ``value``
        itself; duplicates are dropped.  A ``value`` no rule matches is
        returned as the only candidate.
    """
    prefix = _git_prefix(value)
    location = value[len(prefix) :]
    candidates: List[str] = []
    for mirror in mirrors:
        source = mirror.source[len(_git_prefix(mirror.source)) :]
        if _prefix_matches(location, source):
            target = mirror.target
            if prefix and not _git_prefix(target):
                target = prefix + target
            rewritten = target + location[len(source) :]
            if rewritten not in candidates:
                candidates.append(rewritten)
    if value not in candidates:
        candidates.append(value)
    return candidates


def project_channel() -> AcceptedChannel:
    """The project channel's accepted config, built in.

    The reserved ``gb`` namespace names the Granite.build project's own
    channel.  A deployment configures it under that name only to pin its
    own keys (and gate); a space may subscribe to it as-is, with this
    accepted config: every release the channel signs is admitted, a new
    major waits for an approval.

    Returns:
        The built-in accepted channel of the project channel.
    """
    return AcceptedChannel(
        name=RESERVED_CATALOGUE_NAME,
        uri=PROJECT_CHANNEL_URI,
        keys=(),
        gate=ChannelGate(auto_admit=parse_range(">=1"), manual_approval=True),
    )


def parse_space_channels(
    raw: Optional[List[Any]],
    accepted: List[AcceptedChannel],
    allow_unaccepted: bool = False,
) -> List[SpaceChannel]:
    """Validate a space.yaml ``channels:`` list against accepted channels.

    Args:
        raw: The ``channels:`` list as loaded from YAML (None when absent).
        accepted: The deployment's accepted channels; every subscription
            must name one, unless ``allow_unaccepted`` is set.
        allow_unaccepted: Keep a subscription to a channel the deployment
            does not accept, with a warning, instead of refusing it.  A
            space still loads with such a subscription; only a step
            reference to that channel fails.  The caller records which
            channels are accepted (the channel pool does), so the failure
            names the server's refusal.

    Returns:
        The subscriptions, in order.

    Raises:
        ValueError: If the list is not a list, an entry is not a mapping or
            holds an unknown field, a name is missing, duplicated, or (when
            ``allow_unaccepted`` is false) not an accepted channel.  Every
            message names the entry and the field.
    """
    accepted_names = {channel.name for channel in accepted}
    subscriptions: List[SpaceChannel] = []
    seen: Dict[str, int] = {}
    for index, item in enumerate(_entries(raw, "channels")):
        where = f"channels entry {_label(item, index)!r}"
        _check_mapping(item, where)
        _check_fields(item, _SUBSCRIPTION_FIELDS, where)
        name = item.get("name")
        if not isinstance(name, str) or not name:
            raise ValueError(f"{where}: name must be a channel name")
        if name in seen:
            raise ValueError(
                f"{where}: name: duplicate channel {name!r} "
                f"(already subscribed at channels entry #{seen[name]})"
            )
        seen[name] = index
        if name not in accepted_names:
            if not allow_unaccepted:
                raise ValueError(
                    f"{where}: name: {name!r} is not an accepted channel "
                    f"(accepted: {', '.join(sorted(accepted_names)) or 'none'})"
                )
            logger.warning(
                "%s: name: %r is not an accepted channel (accepted: %s); "
                "the space keeps the subscription, and a step reference to "
                "it fails because this server does not accept the channel",
                where,
                name,
                ", ".join(sorted(accepted_names)) or "none",
            )
        schedule = item.get("schedule")
        if schedule is not None and (
            not isinstance(schedule, str) or not schedule.strip()
        ):
            raise ValueError(f"{where}: schedule must be a non-empty string")
        narrow = _check_narrow(item.get("narrow"), where)
        subscriptions.append(
            SpaceChannel(
                name=name,
                schedule=schedule or "",
                narrow=narrow,
            )
        )
    return subscriptions


def _entries(raw: Optional[List[Any]], kind: str) -> List[Any]:
    """The entries of a YAML list, [] when absent; a non-list is refused."""
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{kind} must be a list")
    return list(raw)


def _label(item: Any, index: int) -> str:
    """An entry's name, else its position, for error messages."""
    name = item.get("name") if isinstance(item, dict) else None
    if isinstance(name, str) and name:
        return name
    return f"#{index}"


def _check_mapping(item: Any, where: str) -> None:
    if not isinstance(item, dict):
        raise ValueError(f"{where} must be a mapping")


def _check_fields(item: Dict[str, Any], allowed: frozenset, where: str) -> None:
    unknown = sorted(str(key) for key in item if key not in allowed)
    if unknown:
        raise ValueError(f"{where}: unknown field {unknown[0]!r}")


def _check_name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ValueError(
            f"{where}: name must be a channel namespace "
            f"([a-z0-9][a-z0-9-]*), got {value!r}"
        )
    return value


def _check_uri(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where}: uri must be a non-empty string")
    if any(c.isspace() or c == "\\" or ord(c) < 0x20 for c in value):
        raise ValueError(f"{where}: uri must not hold whitespace or backslashes")
    return value


def _check_keys(value: Any, where: str) -> Tuple[str, ...]:
    """The pinned signer fingerprints; () when the entry pins none.

    An empty or absent list is returned as ``()``: whether a channel may be
    accepted without a pinned signer is the deployment's call (see
    :func:`parse_accepted_channels`), not the field's.  Every fingerprint
    listed must be in the form :func:`public_key_fingerprint` produces, so a
    typo'd or mis-spelled key is refused here, not at the first refresh.

    Raises:
        ValueError: If ``value`` is not a list of strings, or a fingerprint
            is not 64 lowercase hex characters.
    """
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(key, str) for key in value
    ):
        raise ValueError(
            f"{where}: keys must list public key fingerprints (64 "
            f"lowercase hex characters), got {value!r}"
        )
    for key in value:
        if not FINGERPRINT_RE.fullmatch(key):
            raise ValueError(
                f"{where}: keys: every fingerprint must be 64 lowercase hex "
                f"characters, got {key!r}"
            )
    return tuple(value)


def _check_gate(value: Any, where: str) -> ChannelGate:
    if value is None:
        return ChannelGate()
    if not isinstance(value, dict):
        raise ValueError(f"{where}: gate must be a mapping")
    _check_fields(value, _GATE_FIELDS, f"{where}: gate")
    auto_admit = None
    if value.get("auto_admit") is not None:
        text = value["auto_admit"]
        if not isinstance(text, str):
            raise ValueError(
                f"{where}: gate: auto_admit must be a version range string, "
                f"got {text!r}"
            )
        try:
            auto_admit = parse_range(text)
        except ValueError as exc:
            raise ValueError(f"{where}: gate: auto_admit: {exc}") from exc
    manual_approval = _check_gate_bool(
        value.get("manual_approval"), where, "manual_approval"
    )
    checks = value.get("checks")
    if checks is None:
        checks = ()
    elif isinstance(checks, (list, tuple)):
        for check in checks:
            if not isinstance(check, str) or not check:
                raise ValueError(
                    f"{where}: gate: checks: every check must be a name "
                    f"(a non-empty string)"
                )
        checks = tuple(checks)
    else:
        raise ValueError(f"{where}: gate: checks must be a list of check names")
    hold_majors = _check_gate_bool(
        value.get("hold_majors"), where, "hold_majors", default=True
    )
    return ChannelGate(
        auto_admit=auto_admit,
        manual_approval=manual_approval,
        checks=checks,
        hold_majors=hold_majors,
    )


def _check_gate_bool(value: Any, where: str, name: str, default: bool = False) -> bool:
    if value is None:
        return default
    if type(value) is not bool:
        raise ValueError(f"{where}: gate: {name} must be true or false")
    return value


def _check_narrow(value: Any, where: str) -> Optional[Narrow]:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{where}: narrow must be a mapping")
    _check_fields(value, _NARROW_FIELDS, f"{where}: narrow")
    steps = value.get("steps", ())
    if "steps" in value and (not isinstance(steps, (list, tuple)) or not steps):
        raise ValueError(f"{where}: narrow: steps must list at least one step name")
    for step in steps:
        if not isinstance(step, str) or not step:
            raise ValueError(
                f"{where}: narrow: steps: every step must be a non-empty string"
            )
    raw_caps = value.get("caps")
    if raw_caps is None:
        raw_caps = {}
    if not isinstance(raw_caps, dict):
        raise ValueError(f"{where}: narrow: caps must be a mapping of step to range")
    caps: Dict[str, Range] = {}
    for step, text in raw_caps.items():
        if not isinstance(step, str) or not step:
            raise ValueError(f"{where}: narrow: caps: every cap must name a step")
        if not isinstance(text, str):
            raise ValueError(
                f"{where}: narrow: caps: the cap on {step!r} must be a "
                f"version range string, got {text!r}"
            )
        try:
            caps[step] = parse_range(text)
        except ValueError as exc:
            raise ValueError(f"{where}: narrow: caps: {step!r}: {exc}") from exc
    if not steps and not caps:
        raise ValueError(f"{where}: narrow must hold steps, caps or both")
    unlisted = sorted(set(caps) - set(steps)) if steps else []
    if unlisted:
        raise ValueError(
            f"{where}: narrow: caps: {unlisted[0]!r} is not in the steps list"
        )
    return Narrow(steps=tuple(steps), caps=caps)
