#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""The ``accepted_channels:`` server setting, its admission gate, and a
space's ``channels:`` subscriptions."""

import re

import pytest

from gbserver.catalogue.channels_config import (
    PROJECT_CHANNEL_URI,
    AcceptedChannel,
    ChannelGate,
    ChannelMirror,
    accepted_channels,
    accepted_channels_with_project,
    admit_decision,
    channel_mirrors,
    mirror_candidates,
    parse_accepted_channels,
    parse_channel_mirrors,
    parse_space_channels,
)
from gbserver.catalogue.semver_range import parse as parse_range
from gbserver.catalogue.semver_range import parse_version
from gbserver.catalogue.settings import override_catalogue_settings
from gbserver.types.deployment import YAML_ONLY_FIELDS, GBServerDeploymentSettings

ACME = {
    "name": "acme",
    "uri": "https://github.com/acme/channel.git",
    "keys": ["ab" * 32],
}


def _accepted(**entry) -> AcceptedChannel:
    """Parse one entry, alone, on a production server (unless told otherwise)."""
    development = entry.pop("_development", False)
    return parse_accepted_channels([{**ACME, **entry}], development=development)[0]


def _reason(entry: dict) -> str:
    with pytest.raises(ValueError) as err:
        _accepted(**entry)
    return str(err.value)


# parse_accepted_channels -------------------------------------------------


def test_minimal_entry():
    channel = _accepted()
    assert channel.name == "acme"
    assert channel.uri == "https://github.com/acme/channel.git"
    assert channel.keys == ("ab" * 32,)
    # A gate left out admits nothing automatically and holds majors back.
    assert channel.gate == ChannelGate(
        auto_admit=None, manual_approval=False, checks=(), hold_majors=True
    )


def test_full_entry():
    channel = _accepted(
        gate={
            "auto_admit": ">=2,<3",
            "manual_approval": True,
            "checks": ["trivy", "licence"],
            "hold_majors": False,
        }
    )
    assert channel.gate.auto_admit is not None
    assert channel.gate.auto_admit.matches("2.5.0")
    assert not channel.gate.auto_admit.matches("3.0.0")
    assert channel.gate.manual_approval is True
    assert channel.gate.checks == ("trivy", "licence")
    assert channel.gate.hold_majors is False


def test_empty_list():
    assert parse_accepted_channels(None) == []
    assert parse_accepted_channels([]) == []


def test_not_a_list():
    with pytest.raises(ValueError, match="accepted_channels must be a list"):
        parse_accepted_channels({"name": "acme"})


def test_entry_not_a_mapping():
    with pytest.raises(ValueError, match="must be a mapping"):
        parse_accepted_channels(["acme"])


def test_unknown_field():
    assert "unknown field 'colour'" in _reason({"colour": "blue"})


def test_unknown_gate_field():
    assert "unknown field 'colour'" in _reason(
        {"gate": {"auto_admit": ">=2", "colour": "blue"}}
    )


def test_invalid_name():
    for bad in (None, "", "Acme", "acme channel", "ac/me", 7):
        assert "name must be a channel namespace" in _reason({"name": bad})


def test_missing_uri():
    with pytest.raises(ValueError, match="uri must be a non-empty string"):
        parse_accepted_channels([{"name": "acme", "keys": ["ab" * 32]}])
    assert "uri must be a non-empty string" in _reason({"uri": None})


def test_invalid_uri():
    for bad in ("https://acme/channel .git", "https://acme/chan\\nel"):
        assert "uri must not hold whitespace or backslashes" in _reason({"uri": bad})


def test_keys_must_list_fingerprints():
    for bad in ("ab" * 32, [7]):
        assert "keys must list public key fingerprints" in _reason({"keys": bad})


def test_keys_fingerprint_format():
    # A key must be a fingerprint in the form public_key_fingerprint
    # produces (64 lowercase hex), so a typo'd key is refused here, not
    # at the first refresh.
    for bad in (
        "SHA256:0f2a",
        "ab" * 31,
        "ab" * 33,
        "AB" * 32,
        "xy" * 32,
        "  ",
        "ab" * 31 + "g",
    ):
        assert "every fingerprint must be 64 lowercase hex" in _reason({"keys": [bad]})


def test_a_channel_without_a_pinned_signer_is_refused_on_production():
    # No pinned signer public key or fingerprint: a production server
    # refuses the channel outright.
    for bad in (None, []):
        reason = _reason({"keys": bad})
        assert "no signer public key or fingerprint is pinned" in reason
        assert "development server" in reason
    # The same entry with a pinned key is accepted.
    assert _accepted().keys == ("ab" * 32,)


def test_a_channel_without_a_pinned_signer_is_allowed_on_development(caplog):
    # On a development server the channel is accepted with empty keys —
    # and the allowance is loud: a warning names the entry.
    with caplog.at_level("WARNING"):
        channel = _accepted(keys=[], _development=True)
    assert channel.keys == ()
    absent = {key: value for key, value in ACME.items() if key != "keys"}
    assert parse_accepted_channels([absent], development=True)[0].keys == ()
    warnings = [
        record.message
        for record in caplog.records
        if "no signer public key or fingerprint is pinned" in record.message
    ]
    assert len(warnings) == 2, caplog.records
    assert "accepted_channels entry 'acme'" in warnings[0]


def test_duplicate_name():
    other = {**ACME, "uri": "https://github.com/acme/other.git"}
    with pytest.raises(ValueError, match="duplicate channel name 'acme'"):
        parse_accepted_channels([ACME, other])


def test_duplicate_uri():
    other = {**ACME, "name": "acme-2"}
    with pytest.raises(ValueError, match="duplicate channel uri"):
        parse_accepted_channels([ACME, other])


def test_gb_reserved():
    assert "reserved for the project channel" in _reason(
        {"name": "gb", "uri": "https://github.com/acme/channel.git"}
    )


def test_gb_project_channel():
    channel = _accepted(name="gb", uri=PROJECT_CHANNEL_URI)
    assert channel.name == "gb"


def test_gate_bad_types():
    assert "auto_admit must be a version range string" in _reason(
        {"gate": {"auto_admit": 2}}
    )
    assert "auto_admit" in _reason({"gate": {"auto_admit": ">=two"}})
    assert "manual_approval must be true or false" in _reason(
        {"gate": {"manual_approval": "no"}}
    )
    assert "hold_majors must be true or false" in _reason({"gate": {"hold_majors": 1}})
    assert "checks must be a list of check names" in _reason(
        {"gate": {"checks": "trivy"}}
    )
    assert "every check must be a name" in _reason({"gate": {"checks": ["trivy", ""]}})


def test_gate_none_is_the_default():
    assert _accepted(gate=None).gate == ChannelGate()


# The setting, read the way catalogue server settings are ----------------


def test_setting_is_yaml_only():
    assert "accepted_channels" in YAML_ONLY_FIELDS


def test_setting_accessor():
    settings = GBServerDeploymentSettings(accepted_channels=[ACME])
    with override_catalogue_settings(settings):
        assert accepted_channels() == [
            AcceptedChannel(name="acme", uri=ACME["uri"], keys=("ab" * 32,))
        ]
    # A channel without a pinned signer is refused on a production server
    # and accepted, with empty keys, on a development one (the default
    # standalone settings are a development server).
    unpinned = {"name": "acme", "uri": ACME["uri"], "keys": []}
    production = GBServerDeploymentSettings(
        mode="shared", deployment_name="prod", accepted_channels=[unpinned]
    )
    with override_catalogue_settings(production):
        with pytest.raises(
            ValueError, match="no signer public key or fingerprint is pinned"
        ):
            accepted_channels()
    development = GBServerDeploymentSettings(accepted_channels=[unpinned])
    with override_catalogue_settings(development):
        assert accepted_channels() == [
            AcceptedChannel(name="acme", uri=ACME["uri"], keys=())
        ]


def test_accepted_channels_with_the_project_channel():
    # The built-in gb channel is accepted whether or not the deployment
    # configures it, and a configured gb replaces the built-in entry.
    with override_catalogue_settings(GBServerDeploymentSettings()):
        assert [c.name for c in accepted_channels_with_project()] == ["gb"]
    with override_catalogue_settings(
        GBServerDeploymentSettings(accepted_channels=[ACME])
    ):
        assert [c.name for c in accepted_channels_with_project()] == ["acme", "gb"]
    configured_gb = {
        "name": "gb",
        "uri": PROJECT_CHANNEL_URI,
        "keys": ["cd" * 32],
    }
    with override_catalogue_settings(
        GBServerDeploymentSettings(accepted_channels=[configured_gb])
    ):
        (gb,) = accepted_channels_with_project()
        assert gb.keys == ("cd" * 32,)


# semver_range ------------------------------------------------------------


def test_range_operators():
    assert parse_range("==2.1.3").matches("2.1.3")
    assert not parse_range("==2.1.3").matches("2.1.4")
    assert parse_range(">=2.0.0").matches("2.0.0")
    assert parse_range(">=2.0.0").matches("3.1.0")
    assert not parse_range(">=2.0.0").matches("1.9.9")
    assert parse_range(">2.0.0").matches("2.0.1")
    assert not parse_range(">2.0.0").matches("2.0.0")
    assert parse_range("<=2.0.0").matches("2.0.0")
    assert not parse_range("<=2.0.0").matches("2.0.1")
    assert parse_range("<2.0.0").matches("1.9.9")
    assert not parse_range("<2.0.0").matches("2.0.0")


def test_range_conjunction_and_padding():
    # Partial versions are padded with zeros: ">=2,<3" admits every 2.x.
    two_x = parse_range(">=2,<3")
    assert two_x.matches("2.0.0")
    assert two_x.matches("2.99.1")
    assert not two_x.matches("1.9.9")
    assert not two_x.matches("3.0.0")
    # Whitespace around a clause is ignored.
    assert parse_range(">=2.0.0, <3.0.0").matches("2.5.0")


def test_range_errors():
    for bad in ("", "   ", None, "2.0.0", ">= ", "=>2", ">=2.0.0.0", ">=v2"):
        with pytest.raises(ValueError):
            parse_range(bad)


def test_parse_version():
    assert parse_version("2") == (2, 0, 0)
    assert parse_version("2.1") == (2, 1, 0)
    assert parse_version("2.1.3") == (2, 1, 3)
    with pytest.raises(ValueError):
        parse_version("2.")


def test_parse_version_rejects_leading_zeros():
    # One spelling per version: "02" is not an alias of "2".
    for bad in ("02", "2.03", "02.1.3"):
        with pytest.raises(ValueError):
            parse_version(bad)


def test_range_baseline_major():
    # The smallest major a version in the range can have: the floor the
    # hold_majors gate holds a first admission against.
    assert parse_range(">=2").baseline_major == 2
    assert parse_range(">=2,<3").baseline_major == 2
    assert parse_range(">1").baseline_major == 1
    assert parse_range("==2.5.0").baseline_major == 2
    # A range with no lower bound starts at major 1, so a first release at
    # 1.0.0 is admitted under hold_majors.
    assert parse_range("<3").baseline_major == 1


# admit_decision ----------------------------------------------------------


def _gate(**gate) -> ChannelGate:
    return _accepted(gate=gate or None).gate


def test_admit_in_range():
    gate = _gate(auto_admit=">=2,<3")
    assert admit_decision(gate, "2.5.0", ["2.4.0"]) == "admit"
    # With nothing admitted yet the baseline is the range's own floor
    # (major 2), which 2.5.0 does not exceed.
    assert admit_decision(gate, "2.5.0", []) == "admit"


def test_hold_majors_first_admission_without_a_lower_bound():
    # A range with no lower bound uses the baseline 1, so a channel's first
    # release at 1.0.0 is admitted.
    gate = _gate(auto_admit="<3")
    assert admit_decision(gate, "1.0.0", []) == "admit"
    assert admit_decision(gate, "2.0.0", []) == "reject"


def test_admit_pending_for_checks():
    gate = _gate(auto_admit=">=2,<3", checks=["trivy"])
    assert admit_decision(gate, "2.5.0", ["2.4.0"]) == "pending"


def test_hold_majors():
    gate = _gate(auto_admit=">=2")
    # A new major is never auto-admitted; without manual approval it is
    # rejected, with it the version waits.
    assert admit_decision(gate, "3.0.0", ["2.4.0"]) == "reject"
    pending = _gate(auto_admit=">=2", manual_approval=True)
    assert admit_decision(pending, "3.0.0", ["2.4.0"]) == "pending"
    # An equal or lower major is not held back.
    assert admit_decision(gate, "2.9.9", ["2.4.0", "2.9.0"]) == "admit"
    assert admit_decision(gate, "2.0.1", ["2.4.0"]) == "admit"
    # Turned off, a new major in range is admitted.
    relaxed = _gate(auto_admit=">=2", hold_majors=False)
    assert admit_decision(relaxed, "3.0.0", ["2.4.0"]) == "admit"


def test_hold_majors_on_first_admission():
    # With nothing admitted yet, the baseline is the major of the range's
    # lower bound: a channel whose admission state is empty (configured
    # after publication, or reset) cannot be initialised at 99.x.
    gate = _gate(auto_admit=">=2")
    assert admit_decision(gate, "2.5.0", []) == "admit"
    assert admit_decision(gate, "99.0.0", []) == "reject"
    pending = _gate(auto_admit=">=2", manual_approval=True)
    assert admit_decision(pending, "99.0.0", []) == "pending"
    # Turned off, the first admission may be any major in range.
    relaxed = _gate(auto_admit=">=2", hold_majors=False)
    assert admit_decision(relaxed, "99.0.0", []) == "admit"
    # A bounded range holds the same line: ">=2,<3" never admits 3.x.
    bounded = _gate(auto_admit=">=2,<3")
    assert admit_decision(bounded, "2.5.0", []) == "admit"


def test_out_of_range():
    gate = _gate(auto_admit=">=2,<3")
    assert admit_decision(gate, "3.0.0", ["2.4.0"]) == "reject"
    pending = _gate(auto_admit=">=2,<3", manual_approval=True)
    assert admit_decision(pending, "3.0.0", ["2.4.0"]) == "pending"


def test_no_range():
    assert admit_decision(_gate(), "2.5.0", ["2.4.0"]) == "reject"
    manual = _gate(manual_approval=True)
    assert admit_decision(manual, "2.5.0", ["2.4.0"]) == "pending"


def test_admit_decision_bad_version():
    with pytest.raises(ValueError):
        admit_decision(_gate(auto_admit=">=2"), "two", ["2.0.0"])
    with pytest.raises(ValueError):
        admit_decision(_gate(auto_admit=">=2"), "2.0.0", ["two"])


def test_admit_decision_validates_version_without_range():
    # The version is parsed even when no auto_admit range is set to match
    # it against, so a malformed version never falls through to pending
    # or reject silently.
    with pytest.raises(ValueError):
        admit_decision(_gate(), "2.x", [])
    with pytest.raises(ValueError):
        admit_decision(_gate(manual_approval=True), "latest", [])


# parse_space_channels ----------------------------------------------------


def _space(raw, accepted=None):
    return parse_space_channels(
        raw, accepted if accepted is not None else [_accepted()]
    )


def _space_reason(entry: dict, accepted=None) -> str:
    with pytest.raises(ValueError) as err:
        _space([entry], accepted)
    return str(err.value)


def _narrow_reason(narrow: dict) -> str:
    with pytest.raises(ValueError) as err:
        _space([{"name": "acme", "narrow": narrow}])
    return str(err.value)


def test_space_subscription():
    (channel,) = _space(
        [
            {
                "name": "acme",
                "schedule": "0 6 * * *",
                "narrow": {
                    "steps": ["train", "evaluate"],
                    "caps": {"train": "<3"},
                },
            }
        ]
    )
    assert channel.name == "acme"
    assert channel.schedule == "0 6 * * *"
    assert channel.narrow is not None
    assert channel.narrow.steps == ("train", "evaluate")
    assert channel.narrow.caps["train"].matches("2.9.0")
    assert not channel.narrow.caps["train"].matches("3.0.0")


def test_space_minimal_subscription():
    (channel,) = _space([{"name": "acme"}])
    assert channel.schedule == ""
    assert channel.narrow is None


def test_space_empty_list():
    assert _space(None) == []
    assert _space([]) == []


def test_space_not_a_list():
    with pytest.raises(ValueError, match="channels must be a list"):
        _space({"name": "acme"})


def test_space_entry_not_a_mapping():
    with pytest.raises(ValueError, match="must be a mapping"):
        _space(["acme"])


def test_space_unknown_field():
    assert "unknown field 'colour'" in _space_reason({"name": "acme", "colour": "blue"})


def test_space_name_required():
    assert "name must be a channel name" in _space_reason({})


def test_space_name_must_be_accepted():
    assert "not an accepted channel" in _space_reason({"name": "other"})
    # With no channel accepted, every name is refused.
    assert "not an accepted channel" in _space_reason({"name": "acme"}, accepted=[])


def test_space_duplicate_names():
    # A channel listed twice would drop the narrowing of one entry.
    with pytest.raises(ValueError, match="duplicate channel 'acme'"):
        _space([{"name": "acme"}, {"name": "acme"}])


def test_space_unaccepted_can_be_kept():
    # The space loader keeps a subscription to a channel the server does
    # not accept, so the space still loads; a reference to it fails later.
    (channel,) = parse_space_channels(
        [{"name": "other"}], [_accepted()], allow_unaccepted=True
    )
    assert channel.name == "other"


def test_space_priority_refused():
    assert "unknown field 'priority'" in _space_reason({"name": "acme", "priority": 1})


def test_space_schedule():
    assert "schedule must be a non-empty string" in _space_reason(
        {"name": "acme", "schedule": " "}
    )
    assert "schedule must be a non-empty string" in _space_reason(
        {"name": "acme", "schedule": 6}
    )


def test_space_narrow():
    assert "narrow must be a mapping" in _narrow_reason(["train"])
    assert "unknown field 'colour'" in _narrow_reason(
        {"steps": ["train"], "colour": "blue"}
    )
    for bad in (None, [], "", "train"):
        assert "steps must list at least one step name" in _narrow_reason(
            {"steps": bad}
        )
    assert "every step must be a non-empty string" in _narrow_reason(
        {"steps": ["train", ""]}
    )
    assert "caps must be a mapping of step to range" in _narrow_reason(
        {"steps": ["train"], "caps": ["<3"]}
    )
    assert "must be a version range string" in _narrow_reason(
        {"steps": ["train"], "caps": {"train": 3}}
    )
    assert "train" in _narrow_reason({"steps": ["train"], "caps": {"train": "<three"}})


def test_space_caps_must_name_a_listed_step():
    # A cap on a step the narrowing does not list would be dead config.
    assert "not in the steps list" in _narrow_reason(
        {"steps": ["train"], "caps": {"evaluate": "<3"}}
    )


# channel_mirrors --------------------------------------------------------


def _mirrors(raw) -> list:
    """Parse a channel_mirrors list, alone."""
    return parse_channel_mirrors(raw)


def _mirror_reason(raw) -> str:
    with pytest.raises(ValueError) as err:
        _mirrors(raw)
    return str(err.value)


def test_mirror_rules_parse_in_order():
    mirrors = _mirrors(
        [
            {"from": "https://github.com/acme", "to": "https://git.internal/acme"},
            {"from": "https://registry.acme.io", "to": "http://registry.internal:5000"},
        ]
    )
    assert mirrors == [
        ChannelMirror(
            source="https://github.com/acme", target="https://git.internal/acme"
        ),
        ChannelMirror(
            source="https://registry.acme.io", target="http://registry.internal:5000"
        ),
    ]


def test_mirror_rules_default_to_empty():
    assert _mirrors(None) == []


def test_mirror_rule_errors():
    assert "channel_mirrors must be a list" in _mirror_reason("nope")
    assert "must be a mapping" in _mirror_reason(["nope"])
    assert "unknown field 'src'" in _mirror_reason(
        [{"from": "a", "to": "b", "src": "c"}]
    )
    assert "from must be a non-empty string" in _mirror_reason([{"to": "b"}])
    assert "to must be a non-empty string" in _mirror_reason([{"from": "a"}])
    assert "from must be a non-empty string" in _mirror_reason(
        [{"from": "", "to": "b"}]
    )
    assert "whitespace or backslashes" in _mirror_reason([{"from": "a b", "to": "c"}])
    assert "whitespace or backslashes" in _mirror_reason([{"from": "a", "to": "c\\d"}])


def test_mirror_candidates_rewrite_prefixes_then_the_original():
    mirrors = _mirrors(
        [
            {"from": "https://registry.acme.io", "to": "https://reg.internal:5000"},
            {"from": "https://registry.acme.io/acme", "to": "https://deep.example"},
        ]
    )
    candidates = mirror_candidates("https://registry.acme.io/acme", mirrors)
    assert candidates == [
        "https://reg.internal:5000/acme",
        "https://deep.example",
        "https://registry.acme.io/acme",
    ]
    # A value no rule matches comes back alone.
    assert mirror_candidates("git+ssh://git@example.com/acme", mirrors) == [
        "git+ssh://git@example.com/acme"
    ]
    # A rewrite that produces the value itself is not duplicated.
    same = _mirrors([{"from": "https://x", "to": "https://x"}])
    assert mirror_candidates("https://x/y", same) == ["https://x/y"]


def test_mirror_prefixes_match_only_at_a_boundary():
    """A ``from`` prefix captures its own locations, not a longer name.

    Without the boundary, a rule for ``https://github.com/acme`` would
    also rewrite ``https://github.com/acme-tools/x.git`` to the mirror,
    and a bare-host rule for ``https://registry.acme.io`` would capture
    ``https://registry.acme.io.evil.example``: another repository's
    fetches would silently go to the wrong mirror.
    """
    mirrors = _mirrors(
        [{"from": "https://github.com/acme", "to": "https://git.internal/acme"}]
    )
    # The prefix's own repository, and the exact prefix itself: matched.
    assert mirror_candidates("https://github.com/acme/channel.git", mirrors) == [
        "https://git.internal/acme/channel.git",
        "https://github.com/acme/channel.git",
    ]
    assert mirror_candidates("https://github.com/acme", mirrors) == [
        "https://git.internal/acme",
        "https://github.com/acme",
    ]
    # A name that merely shares the start: not matched.
    assert mirror_candidates("https://github.com/acme-tools/x.git", mirrors) == [
        "https://github.com/acme-tools/x.git"
    ]

    host = _mirrors(
        [{"from": "https://registry.acme.io", "to": "https://reg.internal"}]
    )
    # A bare host continues with a port or a path.
    assert mirror_candidates("https://registry.acme.io:5000/acme", host) == [
        "https://reg.internal:5000/acme",
        "https://registry.acme.io:5000/acme",
    ]
    assert mirror_candidates("https://registry.acme.io/acme", host)[0] == (
        "https://reg.internal/acme"
    )
    # A host that merely shares the start is not the same host.
    assert mirror_candidates("https://registry.acme.io.evil.example/x", host) == [
        "https://registry.acme.io.evil.example/x"
    ]

    # A scheme alone is not a boundary: a ``https://`` rule rewrites
    # nothing (it would capture every https location).
    scheme = _mirrors([{"from": "https://", "to": "http://"}])
    assert mirror_candidates("https://registry.acme.io/acme", scheme) == [
        "https://registry.acme.io/acme"
    ]


def test_mirror_rules_match_a_git_prefixed_uri():
    """A ``git+`` location matches a rule written without the prefix.

    The channels README shows an accepted channel URI in the ``git+``
    form next to a mirrors example whose ``from`` is the plain prefix, so
    a rule must rewrite both spellings of the same repository: only the
    transport prefix differs, and a rewrite keeps the value's own.
    """
    mirrors = _mirrors(
        [{"from": "https://github.com/acme", "to": "https://git.internal/acme"}]
    )
    # The documented pair: a git+ channel URI, an unprefixed from:.
    assert mirror_candidates("git+https://github.com/acme/channel.git", mirrors) == [
        "git+https://git.internal/acme/channel.git",
        "git+https://github.com/acme/channel.git",
    ]
    # The unprefixed spelling matches the same rule the same way.
    assert mirror_candidates("https://github.com/acme/channel.git", mirrors) == [
        "https://git.internal/acme/channel.git",
        "https://github.com/acme/channel.git",
    ]
    # A from: written in the git+ form matches the plain spelling too.
    prefixed = _mirrors(
        [{"from": "git+https://github.com/acme", "to": "https://git.internal/acme"}]
    )
    assert mirror_candidates("https://github.com/acme/channel.git", prefixed) == [
        "https://git.internal/acme/channel.git",
        "https://github.com/acme/channel.git",
    ]
    # A to: target that already carries the git+ prefix is used as written.
    local = _mirrors(
        [{"from": "git+file:///repos/acme", "to": "git+file:///mirror/acme"}]
    )
    assert mirror_candidates("git+file:///repos/acme/steps", local) == [
        "git+file:///mirror/acme/steps",
        "git+file:///repos/acme/steps",
    ]
    # An OCI or PyPI base never carries the prefix and matches as written.
    oci = _mirrors([{"from": "https://registry.example", "to": "https://reg.internal"}])
    assert mirror_candidates("https://registry.example/acme", oci) == [
        "https://reg.internal/acme",
        "https://registry.example/acme",
    ]


def test_mirror_rules_are_read_from_the_settings():
    settings = GBServerDeploymentSettings(
        channel_mirrors=[{"from": "https://a", "to": "https://b"}]
    )
    with override_catalogue_settings(settings):
        assert channel_mirrors() == [
            ChannelMirror(source="https://a", target="https://b")
        ]


def test_the_readme_mirror_example_survives_the_url_policy():
    """Every documented mirror target is a URL the fetch layer accepts.

    Plain HTTP is refused off loopback by the URL policy every OCI and PyPI
    fetch goes through, so a README example with an ``http://`` internal
    mirror target would fail the first time an admin tried it: the example
    must show an ``https`` target (or a loopback one).
    """
    from pathlib import Path

    import yaml

    from gbcommon.catalogue.distribution import _validate_url

    readme = (
        Path(__file__).resolve().parents[3] / "docs" / "channels" / "README.md"
    ).read_text(encoding="utf-8")
    blocks = [
        yaml.safe_load(block)
        for block in re.findall(r"```yaml\n(.*?)```", readme, re.DOTALL)
    ]
    mirrored = [
        rule
        for block in blocks
        if isinstance(block, dict) and "channel_mirrors" in block
        for rule in block["channel_mirrors"]
    ]
    assert mirrored, "the README must show a channel_mirrors example"
    for rule in mirrored:
        # A target the policy refuses would make the documented rule fail
        # on first use; _validate_url raises DistributionError when it does.
        _validate_url(rule["to"])


def test_a_trailing_slash_does_not_change_a_mirror_rule():
    for source, target in (
        ("https://github.com/acme/", "https://git.internal/acme"),
        ("https://github.com/acme", "https://git.internal/acme/"),
        ("https://github.com/acme/", "https://git.internal/acme/"),
    ):
        rules = _mirrors([{"from": source, "to": target}])
        assert mirror_candidates("https://github.com/acme/x.git", rules)[0] == (
            "https://git.internal/acme/x.git"
        )
