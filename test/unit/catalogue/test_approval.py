#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for :mod:`gbcommon.catalogue.approval`."""

import hashlib
import json
from dataclasses import replace

import pytest
from click.testing import CliRunner
from libgbtest.catalogue import new_keypair, release_catalogue

from gbcli.commands.command_catalogue import cli
from gbcommon.catalogue.approval import (
    APPROVAL_SCHEMA,
    ApprovalError,
    ApprovalRecord,
    build_approval,
    verify_approval,
)
from gbcommon.catalogue.signing import (
    TrustedSigner,
    public_key_fingerprint,
    sign_blob,
)


@pytest.fixture(name="release")
def _release(tmp_path):
    released = release_catalogue(tmp_path, key_stem="acme-ci")
    security = new_keypair(tmp_path, "security")
    return released, security


def _signed(approval: ApprovalRecord, private_key) -> tuple:
    data = approval.to_canonical_json()
    return data, sign_blob(data, private_key.read_bytes())


def _approvers(*pairs) -> list:
    return [TrustedSigner(name, public.read_bytes()) for name, (_, public) in pairs]


def test_round_trip(release):
    released, _ = release
    approval = build_approval(released.record_json, "org-security")
    data = approval.to_canonical_json()
    obj = json.loads(data)
    assert obj["schema"] == APPROVAL_SCHEMA
    assert list(obj) == sorted(obj)
    assert b" " not in data
    assert obj["record_sha256"] == hashlib.sha256(released.record_json).hexdigest()
    assert obj["commit"] == released.commit and obj["version"] == released.version
    assert ApprovalRecord.from_json(data) == approval


def test_extra_and_missing_keys_are_refused(release):
    released, _ = release
    obj = json.loads(build_approval(released.record_json, "x").to_canonical_json())
    with pytest.raises(ApprovalError, match="unknown key 'extra'"):
        ApprovalRecord.from_json(json.dumps({**obj, "extra": 1}).encode())
    del obj["schema"]
    with pytest.raises(ApprovalError, match="missing key 'schema'"):
        ApprovalRecord.from_json(json.dumps(obj).encode())


def test_verify_passes_and_names_the_approver(release):
    released, security = release
    data, signature = _signed(build_approval(released.record_json, "sec"), security[0])
    name = verify_approval(
        data,
        signature,
        released.record_json,
        _approvers(("org-security", security)),
        released.public_key.read_bytes(),
    )
    assert name == "org-security"


@pytest.mark.parametrize(
    "field, value, message",
    [
        ("record_sha256", "0" * 64, "record sha256"),
        ("commit", "f" * 40, "commit"),
        ("version", "9.9.9", "version"),
        ("catalogue", "other", "catalogue"),
    ],
)
def test_mismatching_field_is_refused(release, field, value, message):
    released, security = release
    approval = replace(build_approval(released.record_json, "sec"), **{field: value})
    data, signature = _signed(approval, security[0])
    with pytest.raises(ApprovalError, match=message):
        verify_approval(
            data,
            signature,
            released.record_json,
            _approvers(("org-security", security)),
            released.public_key.read_bytes(),
        )


def test_untrusted_key_is_refused_before_parsing(release, tmp_path):
    released, security = release
    mallory = new_keypair(tmp_path, "mallory")
    data, signature = _signed(build_approval(released.record_json, "sec"), mallory[0])
    with pytest.raises(ApprovalError, match="no trusted approver.*org-security"):
        verify_approval(
            data,
            signature,
            released.record_json,
            _approvers(("org-security", security)),
            released.public_key.read_bytes(),
        )
    # Garbage signed by nobody trusted fails on the signature, not the JSON.
    with pytest.raises(ApprovalError, match="no trusted approver"):
        verify_approval(
            b"not json",
            signature,
            released.record_json,
            _approvers(("org-security", security)),
            released.public_key.read_bytes(),
        )


def test_release_signer_key_is_refused(release):
    released, _ = release
    data, signature = _signed(
        build_approval(released.record_json, "ci"), released.private_key
    )
    with pytest.raises(ApprovalError, match="release signer's key; a second key"):
        verify_approval(
            data,
            signature,
            released.record_json,
            [TrustedSigner("acme-ci-too", released.public_key.read_bytes())],
            released.public_key.read_bytes(),
        )


def test_fingerprint_ignores_pem_wrapping(release):
    released, security = release
    pem = released.public_key.read_bytes()
    assert public_key_fingerprint(pem) == public_key_fingerprint(pem + b"\n\n")
    assert public_key_fingerprint(pem) != public_key_fingerprint(
        security[1].read_bytes()
    )


# -- gb catalogue approve -------------------------------------------------


def _approve(released, key, tmp_path):
    record = tmp_path / "record.json"
    record.write_bytes(released.record_json)
    signature = tmp_path / "record.sig"
    signature.write_text(released.signature)
    return CliRunner().invoke(
        cli,
        [
            "approve",
            "--record",
            str(record),
            "--signature",
            str(signature),
            "--key",
            str(key),
            "--approver",
            "org-security",
            "--out",
            str(tmp_path / "out"),
        ],
    )


def test_cli_approve_writes_a_verifying_approval(release, tmp_path):
    released, security = release
    result = _approve(released, security[0], tmp_path)
    assert result.exit_code == 0, result.output
    catalogue = json.loads(released.record_json)["catalogue"]
    path = tmp_path / "out" / catalogue / f"{released.version}.json"
    assert result.output.split() == [str(path), str(path.with_suffix(".sig"))]
    name = verify_approval(
        path.read_bytes(),
        path.with_suffix(".sig").read_text(),
        released.record_json,
        _approvers(("org-security", security)),
        released.public_key.read_bytes(),
    )
    assert name == "org-security"
    assert json.loads(path.read_bytes())["approved_by"] == "org-security"


def test_cli_approve_refuses_the_release_key(release, tmp_path):
    released, _ = release
    result = _approve(released, released.private_key, tmp_path)
    assert result.exit_code == 1
    assert "second key" in result.output
    assert not (tmp_path / "out").exists()
