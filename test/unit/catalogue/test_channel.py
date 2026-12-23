#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for :mod:`gbcommon.catalogue.channel` and the ``gb channel`` CLI."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from libgbtest.catalogue import new_keypair

from gbcli.commands.command_channel import cli
from gbcommon.catalogue.channel import (
    CHANNEL_INDEX_SCHEMA,
    ChannelDistribution,
    ChannelError,
    ChannelIndex,
    ChannelRepository,
    ChannelStep,
    VersionRange,
    channel_index_package,
    load_channel_index,
    oci_distribution_target,
    parse_channel_index,
    pypi_distribution_package,
    sign_channel_index,
    step_distribution_path,
    verify_channel_index,
)
from gbcommon.catalogue.signing import SignatureError, generate_keypair

_SIGNER = "ab" * 32
_URI = "https://github.com/acme/eval-steps.git"


def _index(**overrides: object) -> dict:
    """A valid channel index mapping, with optional overrides."""
    data: dict = {
        "channel": "acme",
        "repositories": [
            {
                "uri": _URI,
                "signer": _SIGNER,
                "steps": {
                    "eval/score": {"versions": ["2.3.0", "2.4.1"]},
                    "eval/judge": {
                        "range": ">=1.2,<2",
                        "withdrawn": ["1.3.0"],
                    },
                },
            }
        ],
    }
    data.update(overrides)
    return data


def _channel_dir(tmp_path: Path, data: "dict | str", name: str = "channel") -> Path:
    """Write a channel.yaml; return its directory.

    ``data`` is a mapping (dumped here) or an already serialised document.
    """
    root = tmp_path / name
    root.mkdir()
    text = data if isinstance(data, str) else yaml.safe_dump(data, sort_keys=False)
    (root / "channel.yaml").write_text(text, encoding="utf-8")
    return root


# ---------------------------------------------------------------------------
# VersionRange
# ---------------------------------------------------------------------------


def test_version_range_matches() -> None:
    rng = VersionRange(">=1.2,<2")
    assert rng.matches("1.2.0")
    assert rng.matches("1.9.9")
    assert not rng.matches("1.1.9")
    assert not rng.matches("2.0.0")


def test_version_range_operators() -> None:
    assert VersionRange(">1.2").matches("1.2.1")
    assert not VersionRange(">1.2").matches("1.2.0")
    assert VersionRange("<=1.2").matches("1.2.0")
    assert not VersionRange("<=1.2").matches("1.2.1")
    assert VersionRange("==1.2.3").matches("1.2.3")
    assert not VersionRange("==1.2.3").matches("1.2.4")
    assert VersionRange("<2").matches("1.0.0")
    assert not VersionRange("<2").matches("2.0.0")


def test_version_range_single_clause() -> None:
    assert VersionRange(">=1.0.0").matches("1.0.0")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "  ",
        "1.2",
        ">=1.2.3.4",
        "=>1.2.3",
        ">= 1.2,",
        ">=1.2,,<2",
        ">=1.2 and <2",
        "~=1.2",
        42,
    ],
)
def test_version_range_rejects_bad(text: object) -> None:
    with pytest.raises(ChannelError, match="range"):
        VersionRange(text)


def test_version_range_rejects_bad_version() -> None:
    with pytest.raises(ChannelError, match="MAJOR.MINOR.PATCH"):
        VersionRange(">=1.2").matches("1.2")


def test_version_range_equality_and_str() -> None:
    assert VersionRange(">=1.2,<2") == VersionRange(">=1.2,<2")
    assert VersionRange(">=1.2,<2") != VersionRange(">=1.2")
    assert str(VersionRange(">=1.2, <2")) == ">=1.2,<2"


# ---------------------------------------------------------------------------
# ChannelStep
# ---------------------------------------------------------------------------


def test_step_matches_versions() -> None:
    step = ChannelStep(versions=("2.3.0", "2.4.1"))
    assert step.matches("2.3.0")
    assert step.matches("2.4.1")
    assert not step.matches("2.5.0")


def test_step_matches_range() -> None:
    step = ChannelStep(range=">=1.2,<2")
    assert step.matches("1.5.0")
    assert not step.matches("2.0.0")


def test_step_withdrawn_never_matches() -> None:
    step = ChannelStep(range=">=1.2,<2", withdrawn=("1.3.0",))
    assert not step.matches("1.3.0")
    assert step.matches("1.4.0")
    listed = ChannelStep(versions=("1.0.0",), withdrawn=("1.0.0",))
    assert not listed.matches("1.0.0")


def test_step_matches_rejects_bad_version() -> None:
    with pytest.raises(ChannelError, match="MAJOR.MINOR.PATCH"):
        ChannelStep(versions=("1.0.0",)).matches("1.0")


def test_step_matches_rejects_alias_version_spellings() -> None:
    # "01.2.3" is numerically the withdrawn "1.2.3" but string-distinct;
    # the alias spelling is refused outright instead of slipping past the
    # withdrawal, and so is an alias in a directly-constructed entry.
    step = ChannelStep(range=">=1.2,<2", withdrawn=("1.2.3",))
    with pytest.raises(ChannelError, match="MAJOR.MINOR.PATCH"):
        step.matches("01.2.3")
    alias_entry = ChannelStep(range=">=1.2,<2", withdrawn=("01.2.3",))
    with pytest.raises(ChannelError, match="MAJOR.MINOR.PATCH"):
        alias_entry.matches("1.2.3")


def test_step_matches_compares_versions_numerically() -> None:
    # The withdrawn and listed versions compare as parsed triples, not
    # strings, so a withdrawn version is never distributed.
    step = ChannelStep(versions=("1.2.3", "1.4.0"), withdrawn=("1.3.0",))
    assert step.matches("1.2.3")
    assert not step.matches("1.3.0")
    assert step.matches("1.4.0")


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------


def test_parse_full_example() -> None:
    index = parse_channel_index(_index())
    assert index.channel == "acme"
    assert index.repositories == (
        ChannelRepository(
            uri=_URI,
            signer=_SIGNER,
            records="",
            steps={
                "eval/score": ChannelStep(versions=("2.3.0", "2.4.1")),
                "eval/judge": ChannelStep(range=">=1.2,<2", withdrawn=("1.3.0",)),
            },
        ),
    )


def test_parse_records_and_default_steps() -> None:
    index = parse_channel_index(
        _index(
            repositories=[
                {
                    "uri": _URI,
                    "signer": _SIGNER,
                    "records": "https://records.example.com/acme-eval.git",
                },
                {"uri": "https://github.com/acme/train-steps.git", "signer": "cd" * 32},
            ]
        )
    )
    first, second = index.repositories
    assert first.records == "https://records.example.com/acme-eval.git"
    assert second.records == ""
    assert second.steps == {}


@pytest.mark.parametrize(
    "records",
    [
        "https://records.example.com/acme",
        "http://localhost:8080/records",
        "ssh://git@records.example.com/acme",
        "file:///records/acme",
    ],
)
def test_parse_accepts_records_uri_schemes(records: str) -> None:
    # Only the human-facing forms of the transports the server's fetch
    # layer policy knows: it prefixes them with git+ and applies its own
    # rules (plain-HTTP git stays loopback-only).
    index = parse_channel_index(
        _index(repositories=[{"uri": _URI, "signer": _SIGNER, "records": records}])
    )
    assert index.repositories[0].records == records


@pytest.mark.parametrize(
    "records",
    [
        "ftp://records.example.com/acme",  # not a scheme a source may use
        "git://records.example.com/acme",  # the native git protocol has no
        # transport the server's fetch policy allows
        "javascript:alert(1)",  # no :// at all
        "records.example.com/acme",
        "https://records.example.com/ac me",  # whitespace
        "https://records.example.com/ac\\me",  # backslash
        "https://records.example.com/ac\x01me",  # control character
        "  ",
    ],
)
def test_parse_refuses_bad_records_uri(records: str) -> None:
    # The records URI is the one URL-shaped field a channel signer can
    # point anywhere, so it is validated like any URI the server fetches.
    data = _index(repositories=[{"uri": _URI, "signer": _SIGNER, "records": records}])
    with pytest.raises(ChannelError, match="records:"):
        parse_channel_index(data)


# ---------------------------------------------------------------------------
# distributions
# ---------------------------------------------------------------------------

_OCI_BASE = "https://registry.acme.io/acme"
_PYPI_BASE = "https://index.acme.io/simple"


def _repository(**overrides: object) -> dict:
    """A valid repositories entry, with optional overrides."""
    data: dict = {"uri": _URI, "signer": _SIGNER, "steps": {}}
    data.update(overrides)
    return data


def test_parse_distributions() -> None:
    index = parse_channel_index(
        _index(
            repositories=[
                _repository(
                    distributions=[
                        {"type": "oci", "base": _OCI_BASE},
                        {"type": "pypi", "base": _PYPI_BASE},
                    ]
                )
            ]
        )
    )
    assert index.repositories[0].distributions == (
        ChannelDistribution(type="oci", base=_OCI_BASE),
        ChannelDistribution(type="pypi", base=_PYPI_BASE),
    )


def test_parse_distributions_default_to_empty() -> None:
    index = parse_channel_index(_index(repositories=[_repository()]))
    assert index.repositories[0].distributions == ()
    # An explicit null is the same as absence.
    index = parse_channel_index(_index(repositories=[_repository(distributions=None)]))
    assert index.repositories[0].distributions == ()


def test_distributions_are_signed_with_the_index() -> None:
    # The canonical JSON carries the distributions, so a signature covers
    # them: an index whose distributions were changed no longer verifies.
    data = _index(
        repositories=[_repository(distributions=[{"type": "oci", "base": _OCI_BASE}])]
    )
    index = parse_channel_index(data)
    assert b'"distributions":[{"base":' in index.to_canonical_json()
    assert ChannelIndex.from_json(index.to_canonical_json()) == index


@pytest.mark.parametrize(
    "distributions,match",
    [
        ("nope", "must be a list"),
        ([{"type": "oci"}], "must hold exactly a type and a base"),
        ([{"type": "oci", "base": _OCI_BASE, "extra": 1}], "extra: unknown key"),
        ([{"base": _OCI_BASE}], "must hold exactly a type and a base"),
        ([{"type": "http", "base": _OCI_BASE}], "type: must be one of oci, pypi"),
        ([{"type": ["oci"], "base": _OCI_BASE}], "type: must be one of oci, pypi"),
        ([{"type": None, "base": _OCI_BASE}], "type: must be one of oci, pypi"),
        (
            [{"type": {"oci": True}, "base": _OCI_BASE}],
            "type: must be one of oci, pypi",
        ),
        ([{"type": "oci", "base": ""}], "base: must be a non-empty string"),
        ([{"type": "oci", "base": 7}], "base: must be a non-empty string"),
        ([{"type": "oci", "base": "ftp://registry.acme.io"}], "unsupported scheme"),
        ([{"type": "oci", "base": "registry.acme.io/acme"}], "unsupported scheme"),
        ([{"type": "oci", "base": "https://reg.acme.io/ac me"}], "whitespace"),
        ([{"type": "oci", "base": "https://reg.acme.io/ac\\me"}], "backslash"),
        ([{"type": "oci", "base": "https://reg.acme.io/ac\x01me"}], "whitespace"),
        (
            [{"type": "oci", "base": "https://user:pw@reg.acme.io/acme"}],
            "user information",
        ),
        (
            [{"type": "oci", "base": "https://reg.acme.io/acme?x=1"}],
            "query or fragment",
        ),
        (
            [{"type": "oci", "base": "https://reg.acme.io/acme#frag"}],
            "query or fragment",
        ),
        ([{"type": "oci", "base": "https://reg.acme.io"}], None),  # no path is fine
        (
            [
                {"type": "oci", "base": _OCI_BASE},
                {"type": "oci", "base": _OCI_BASE},
            ],
            "already listed",
        ),
    ],
)
def test_parse_distribution_errors(distributions: object, match: "str | None") -> None:
    data = _index(repositories=[_repository(distributions=distributions)])
    if match is None:
        assert parse_channel_index(data).repositories[0].distributions
        return
    with pytest.raises(ChannelError, match=match):
        parse_channel_index(data)


def test_parse_refuses_two_steps_with_the_same_distribution_name() -> None:
    # Both names give the OCI repository and PyPI package component
    # ``eval-score``, so one artifact would have to serve two steps.
    data = _index(
        repositories=[
            _repository(
                steps={
                    "eval/score": {"versions": ["1.0.0"]},
                    "eval-score": {"versions": ["1.0.0"]},
                }
            )
        ]
    )
    with pytest.raises(ChannelError, match="distribution name 'eval-score' collides"):
        parse_channel_index(data)


def test_step_distribution_path() -> None:
    assert step_distribution_path("eval/score") == "eval-score"
    assert step_distribution_path("train") == "train"
    with pytest.raises(ChannelError, match="step name"):
        step_distribution_path("Eval/score")


def test_oci_distribution_target() -> None:
    target = oci_distribution_target(
        ChannelDistribution(type="oci", base=_OCI_BASE), "eval/score", "2.3.0"
    )
    assert target == ("https://registry.acme.io", "acme/eval-score", "2.3.0")
    # A base without a path serves the step at the path's root.
    target = oci_distribution_target(
        ChannelDistribution(type="oci", base="https://registry.acme.io"),
        "eval/score",
        "2.3.0",
    )
    assert target == ("https://registry.acme.io", "eval-score", "2.3.0")
    with pytest.raises(ChannelError, match="version must be"):
        oci_distribution_target(
            ChannelDistribution(type="oci", base=_OCI_BASE), "eval/score", "2.3"
        )


def test_pypi_distribution_package() -> None:
    assert pypi_distribution_package("acme", "eval/score") == "acme-eval-score"
    with pytest.raises(ChannelError, match="channel name"):
        pypi_distribution_package("Acme", "eval/score")


def test_channel_index_package() -> None:
    assert channel_index_package("acme") == "gb-channel-acme"
    with pytest.raises(ChannelError, match="channel name"):
        channel_index_package("nope_x")


def test_parse_refuses_duplicate_repository_uri(tmp_path: Path) -> None:
    data = _index()
    data["repositories"].append({"uri": _URI, "signer": _SIGNER, "steps": {}})
    with pytest.raises(ChannelError, match="uri: .*already listed"):
        parse_channel_index(data)


def test_parse_refuses_canonical_duplicate_repository_uri() -> None:
    data = _index()
    data["repositories"].append(
        {"uri": "https://github.com/acme/eval-steps", "signer": _SIGNER}
    )
    with pytest.raises(ChannelError, match="already listed"):
        parse_channel_index(data)


def test_parse_refuses_step_in_two_repositories() -> None:
    data = _index(
        repositories=[
            {"uri": _URI, "signer": _SIGNER, "steps": {"eval/score": {"range": ">=1"}}},
            {
                "uri": "https://github.com/acme/train-steps.git",
                "signer": "cd" * 32,
                "steps": {"eval/score": {"range": ">=2"}},
            },
        ]
    )
    with pytest.raises(ChannelError) as excinfo:
        parse_channel_index(data)
    assert "steps.eval/score" in str(excinfo.value)
    assert "already distributed" in str(excinfo.value)


@pytest.mark.parametrize(
    "data,match",
    [
        ("nope", "expected a mapping"),
        (_index(extra="nope"), "extra: unknown key"),
        (_index(channel="Acme"), "channel: must match"),
        (_index(channel="acme_x"), "channel: must match"),
        ({}, "channel: missing"),
        (_index(repositories="nope"), "repositories: must be a list"),
        (_index(repositories=[]), None),  # an empty list is allowed
    ],
)
def test_parse_index_level_errors(data: object, match: "str | None") -> None:
    if match is None:
        assert parse_channel_index(data).repositories == ()
        return
    with pytest.raises(ChannelError, match=match):
        parse_channel_index(data)


@pytest.mark.parametrize(
    "repository,match",
    [
        ("nope", "expected a mapping"),
        ({"uri": _URI, "signer": _SIGNER, "extra": 1}, "extra: unknown key"),
        ({"signer": _SIGNER}, "uri: missing"),
        ({"uri": "", "signer": _SIGNER}, "uri: must be a non-empty string"),
        ({"uri": _URI}, "signer: missing"),
        ({"uri": _URI, "signer": "xyz"}, "signer: must be a public key fingerprint"),
        (
            {"uri": _URI, "signer": "AB" * 32},
            "signer: must be a public key fingerprint",
        ),
        ({"uri": _URI, "signer": _SIGNER, "records": 1}, "records: must be a string"),
        ({"uri": _URI, "signer": _SIGNER, "records": "  "}, "records:"),
        ({"uri": _URI, "signer": _SIGNER, "steps": []}, "steps: must be a mapping"),
        (
            {"uri": _URI, "signer": _SIGNER, "steps": {"Eval/x": {"range": ">=1"}}},
            "step name",
        ),
    ],
)
def test_parse_repository_errors(repository: dict, match: str) -> None:
    with pytest.raises(ChannelError, match=match):
        parse_channel_index(_index(repositories=[repository]))


@pytest.mark.parametrize(
    "spec,match",
    [
        ("nope", "expected a mapping"),
        ({"range": ">=1", "extra": 1}, "extra: unknown key"),
        ({"versions": ["1.0.0"], "range": ">=1"}, "exactly one of versions or range"),
        ({}, "one of versions or range is required"),
        ({"versions": []}, "versions: must be a non-empty list"),
        ({"versions": "1.0.0"}, "versions: must be a non-empty list"),
        ({"versions": ["1.0"]}, "versions: must be MAJOR.MINOR.PATCH"),
        ({"versions": [1]}, "versions: must be MAJOR.MINOR.PATCH"),
        ({"range": ">=1.2.3.4"}, "range: invalid range clause"),
        ({"range": ""}, "must be a non-empty string"),
        ({"range": 7}, "range: must be a string"),
        ({"range": ">=1", "withdrawn": "1.0.0"}, "withdrawn: must be a list"),
        (
            {"range": ">=1", "withdrawn": ["1.0"]},
            "withdrawn: must be MAJOR.MINOR.PATCH",
        ),
    ],
)
def test_parse_step_errors(spec: object, match: str) -> None:
    data = _index()
    data["repositories"][0]["steps"]["eval/score"] = spec
    with pytest.raises(ChannelError, match=match):
        parse_channel_index(data)


@pytest.mark.parametrize(
    "spec,field",
    [
        ({"versions": ["01.2.3"]}, "versions"),
        ({"versions": ["1.02.3"]}, "versions"),
        ({"range": ">=1", "withdrawn": ["1.2.03"]}, "withdrawn"),
    ],
)
def test_parse_rejects_leading_zero_versions(spec: dict, field: str) -> None:
    data = _index()
    data["repositories"][0]["steps"]["eval/score"] = spec
    with pytest.raises(ChannelError, match=f"{field}: must be MAJOR.MINOR.PATCH"):
        parse_channel_index(data)


def test_version_range_rejects_leading_zero_bound() -> None:
    with pytest.raises(ChannelError, match="range"):
        VersionRange(">=01.2")


def test_error_names_the_field_path() -> None:
    data = _index()
    data["repositories"][0]["steps"]["eval/judge"]["range"] = "bogus"
    with pytest.raises(ChannelError) as excinfo:
        parse_channel_index(data, source="channel.yaml")
    assert str(excinfo.value).startswith(
        "channel.yaml: repositories[0].steps.eval/judge: range:"
    )


# ---------------------------------------------------------------------------
# canonical JSON and signing
# ---------------------------------------------------------------------------


def test_canonical_json_round_trip() -> None:
    index = parse_channel_index(_index())
    assert ChannelIndex.from_json(index.to_canonical_json()) == index


def test_canonical_json_is_deterministic() -> None:
    index = parse_channel_index(_index())
    obj = json.loads(index.to_canonical_json())
    assert obj["schema"] == CHANNEL_INDEX_SCHEMA
    assert index.to_canonical_json() == json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    # Steps are ordered by name regardless of the file's order.
    reordered = _index()
    steps = reordered["repositories"][0]["steps"]
    reordered["repositories"][0]["steps"] = dict(reversed(list(steps.items())))
    assert (
        parse_channel_index(reordered).to_canonical_json() == index.to_canonical_json()
    )


def test_from_json_rejects_bad_json() -> None:
    with pytest.raises(ChannelError, match="not valid JSON"):
        ChannelIndex.from_json(b"{nope")
    with pytest.raises(ChannelError, match="not valid UTF-8"):
        ChannelIndex.from_json(b"\xff\xfe")
    with pytest.raises(ChannelError, match="schema: must be"):
        ChannelIndex.from_json(b'{"schema": "nope", "channel": "acme"}')


def test_index_step_lookup() -> None:
    index = parse_channel_index(_index())
    repo, step = index.step("eval/judge")
    assert repo.uri == _URI
    assert step.range == ">=1.2,<2"
    with pytest.raises(KeyError):
        index.step("eval/missing")


def test_load_channel_index(tmp_path: Path) -> None:
    root = _channel_dir(tmp_path, _index())
    assert load_channel_index(root).channel == "acme"


def test_load_channel_index_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ChannelError, match="cannot read channel index"):
        load_channel_index(tmp_path / "nope")


def test_load_channel_index_invalid_yaml(tmp_path: Path) -> None:
    root = tmp_path / "channel"
    root.mkdir()
    (root / "channel.yaml").write_text("channel: [unclosed\n", encoding="utf-8")
    with pytest.raises(ChannelError, match="invalid YAML"):
        load_channel_index(root)


def test_sign_and_verify_channel_index(tmp_path: Path) -> None:
    index = parse_channel_index(_index())
    private, public = tmp_path / "k.pem", tmp_path / "k.pub"
    generate_keypair(private, public)
    signature = sign_channel_index(index, private.read_bytes())
    verify_channel_index(index, signature, public.read_bytes())


def test_verify_channel_index_refuses_wrong_key(tmp_path: Path) -> None:
    index = parse_channel_index(_index())
    private, public = tmp_path / "k.pem", tmp_path / "k.pub"
    other_private, _other_public = tmp_path / "o.pem", tmp_path / "o.pub"
    generate_keypair(private, public)
    generate_keypair(other_private, _other_public)
    signature = sign_channel_index(index, other_private.read_bytes())
    with pytest.raises(SignatureError, match="verification failed"):
        verify_channel_index(index, signature, public.read_bytes())


def test_signature_survives_reformatting(tmp_path: Path) -> None:
    # The signature covers the canonical JSON of the parsed index, not the
    # file bytes, so an equivalent reformatting of channel.yaml still verifies.
    index = parse_channel_index(_index())
    private, public = tmp_path / "k.pem", tmp_path / "k.pub"
    generate_keypair(private, public)
    signature = sign_channel_index(index, private.read_bytes())
    reformatted = _channel_dir(
        tmp_path, yaml.safe_dump(_index(), sort_keys=True, default_flow_style=False)
    )
    verify_channel_index(
        load_channel_index(reformatted), signature, public.read_bytes()
    )


def test_signature_refuses_changed_index(tmp_path: Path) -> None:
    index = parse_channel_index(_index())
    private, public = tmp_path / "k.pem", tmp_path / "k.pub"
    generate_keypair(private, public)
    signature = sign_channel_index(index, private.read_bytes())
    changed = parse_channel_index(
        _index(repositories=[dict(_index()["repositories"][0], signer="cd" * 32)])
    )
    with pytest.raises(SignatureError):
        verify_channel_index(changed, signature, public.read_bytes())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _invoke(args: list):
    """Run the channel group with CliRunner, capturing stderr separately."""
    return CliRunner(mix_stderr=False).invoke(cli, args)


def test_cli_check_prints_the_index(tmp_path: Path) -> None:
    root = _channel_dir(tmp_path, _index())
    result = _invoke(["check", str(root)])
    assert result.exit_code == 0, result.output
    assert "channel acme" in result.output
    assert _URI in result.output
    assert "eval/score: versions 2.3.0, 2.4.1" in result.output
    assert "eval/judge: range >=1.2,<2 (withdrawn: 1.3.0)" in result.output


def test_cli_check_refuses_bad_index(tmp_path: Path) -> None:
    root = _channel_dir(tmp_path, _index(channel="Acme"))
    result = _invoke(["check", str(root)])
    assert result.exit_code == 1
    assert "channel: must match" in result.stderr


def test_cli_check_refuses_a_distribution_name_collision(tmp_path: Path) -> None:
    root = _channel_dir(
        tmp_path,
        _index(
            repositories=[
                _repository(
                    steps={
                        "eval/score": {"versions": ["1.0.0"]},
                        "eval-score": {"versions": ["1.0.0"]},
                    }
                )
            ]
        ),
    )
    result = _invoke(["check", str(root)])
    assert result.exit_code == 1
    assert "distribution name 'eval-score' collides" in result.stderr


def test_cli_sign_and_verify(tmp_path: Path) -> None:
    root = _channel_dir(tmp_path, _index())
    private, public = new_keypair(tmp_path, "channel")
    result = _invoke(["sign", str(root), "--key", str(private)])
    assert result.exit_code == 0, result.output
    signature_path = root / "channel.yaml.sig"
    assert signature_path.is_file()
    assert str(signature_path) in result.output
    result = _invoke(["verify", str(root), "--trust", str(public)])
    assert result.exit_code == 0, result.output
    assert "verified channel acme" in result.output


def test_cli_verify_refuses_wrong_key(tmp_path: Path) -> None:
    root = _channel_dir(tmp_path, _index())
    private, _public = new_keypair(tmp_path, "channel")
    _other_private, other_public = new_keypair(tmp_path, "other")
    _invoke(["sign", str(root), "--key", str(private)])
    result = _invoke(["verify", str(root), "--trust", str(other_public)])
    assert result.exit_code == 1
    assert "verification failed" in result.stderr


def test_cli_verify_refuses_missing_signature(tmp_path: Path) -> None:
    root = _channel_dir(tmp_path, _index())
    _private, public = new_keypair(tmp_path, "channel")
    result = _invoke(["verify", str(root), "--trust", str(public)])
    assert result.exit_code == 1


# ---------------------------------------------------------------------------
# CLI: distribution of the signed index
# ---------------------------------------------------------------------------


def _signed_channel(tmp_path: Path) -> "tuple[Path, Path, Path]":
    """A channel directory with a signed index; return (dir, key, public)."""
    root = _channel_dir(tmp_path, _index())
    private, public = new_keypair(tmp_path, "channel")
    assert _invoke(["sign", str(root), "--key", str(private)]).exit_code == 0
    return root, private, public


def test_cli_package_builds_wheel_and_layout(tmp_path: Path) -> None:
    root, _private, _public = _signed_channel(tmp_path)
    result = _invoke(
        ["package", str(root), "--version", "1.0.0", "--out", str(tmp_path / "dist")]
    )
    assert result.exit_code == 0, result.output
    wheel = tmp_path / "dist/gb_channel_acme-1.0.0-py3-none-any.whl"
    assert wheel.is_file()
    assert (tmp_path / "dist/index.json").is_file()
    assert str(wheel) in result.output


def test_cli_package_requires_a_signature(tmp_path: Path) -> None:
    root = _channel_dir(tmp_path, _index())
    result = _invoke(
        ["package", str(root), "--version", "1.0.0", "--out", str(tmp_path / "dist")]
    )
    assert result.exit_code == 1
    assert "gb channel sign" in result.stderr


def test_cli_package_refuses_a_bad_version(tmp_path: Path) -> None:
    root, _private, _public = _signed_channel(tmp_path)
    result = _invoke(
        ["package", str(root), "--version", "latest", "--out", str(tmp_path / "dist")]
    )
    assert result.exit_code == 1
    assert "MAJOR.MINOR.PATCH" in result.stderr


def test_cli_push_oci_round_trip(tmp_path: Path, monkeypatch) -> None:
    from libgbtest.oci import FakeRegistry, serve

    from gbcommon.catalogue.distribution import (
        CHANNEL_INDEX_TAG,
        pull_channel_oci,
    )

    root, _private, _public = _signed_channel(tmp_path)
    assert (
        _invoke(
            [
                "package",
                str(root),
                "--version",
                "1.0.0",
                "--out",
                str(tmp_path / "dist"),
                "--no-wheel",
            ]
        ).exit_code
        == 0
    )
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    result = _invoke(
        [
            "push-oci",
            str(tmp_path / "dist"),
            "--registry",
            "https://registry.example",
            "--repository",
            "acme/channel",
        ]
    )
    assert result.exit_code == 0, result.output
    # The tag defaults to the convention a server reads.
    assert "pushed https://registry.example/acme/channel:index" in result.output

    tree, digest = pull_channel_oci(
        "https://registry.example", "acme/channel", CHANNEL_INDEX_TAG, tmp_path / "p"
    )
    assert digest.startswith("sha256:")
    assert load_channel_index(tree).channel == "acme"


def test_cli_publish_pypi_uploads_the_wheel(tmp_path: Path, monkeypatch) -> None:
    from libgbtest.oci import FakeResponse

    import gbcommon.catalogue.distribution as distribution

    root, _private, _public = _signed_channel(tmp_path)
    assert (
        _invoke(
            [
                "package",
                str(root),
                "--version",
                "1.0.0",
                "--out",
                str(tmp_path / "dist"),
                "--no-oci",
            ]
        ).exit_code
        == 0
    )
    captured: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs: object) -> FakeResponse:
        captured["method"] = method
        captured["url"] = url
        captured.update(kwargs)
        return FakeResponse(200)

    monkeypatch.setattr(distribution, "_request", fake_request)
    monkeypatch.setenv("GB_TEST_PASSWORD", "secret")
    result = _invoke(
        [
            "publish-pypi",
            str(tmp_path / "dist/gb_channel_acme-1.0.0-py3-none-any.whl"),
            "--upload-url",
            "http://127.0.0.1:8081/",
            "--username",
            "demo",
            "--password-env",
            "GB_TEST_PASSWORD",
        ]
    )
    assert result.exit_code == 0, result.output
    assert captured["method"] == "POST"
    fields = captured["data"]
    assert isinstance(fields, dict)
    assert fields["name"] == "gb-channel-acme"
    assert fields["version"] == "1.0.0"
