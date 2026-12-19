#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for :mod:`gbcommon.catalogue.signing`."""

import base64
import stat
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from gbcommon.catalogue.release import ReleaseError, ReleaseRecord
from gbcommon.catalogue.signing import (
    SignatureError,
    TrustedSigner,
    generate_keypair,
    sign_blob,
    verify_blob,
    verify_release,
)

_COMMIT = "0123456789abcdef0123456789abcdef01234567"


def _keypair(tmp_path: Path, name: str = "key") -> tuple[Path, Path]:
    """Generate a key pair in ``tmp_path`` and return (private, public)."""
    private_path = tmp_path / f"{name}-private.pem"
    public_path = tmp_path / f"{name}-public.pem"
    generate_keypair(private_path, public_path)
    return private_path, public_path


def _record_json(source: str = "https://git.example.com/acme/eval-steps") -> bytes:
    """Return a small valid canonical release record (v2 unless no source)."""
    return ReleaseRecord(
        catalogue="acme-eval",
        version="1.2.0",
        commit=_COMMIT,
        steps=(),
        source=source,
    ).to_canonical_json()


def test_generate_keypair_writes_pem_and_private_mode(tmp_path: Path) -> None:
    private_path, public_path = _keypair(tmp_path)

    private_pem = private_path.read_bytes()
    public_pem = public_path.read_bytes()
    assert private_pem.startswith(b"-----BEGIN PRIVATE KEY-----")
    assert public_pem.startswith(b"-----BEGIN PUBLIC KEY-----")
    private_key = serialization.load_pem_private_key(private_pem, password=None)
    public_key = serialization.load_pem_public_key(public_pem)
    assert isinstance(private_key, ec.EllipticCurvePrivateKey)
    assert isinstance(private_key.curve, ec.SECP256R1)
    assert isinstance(public_key, ec.EllipticCurvePublicKey)
    assert stat.S_IMODE(private_path.stat().st_mode) == 0o600


def test_generate_keypair_tightens_existing_private_mode(tmp_path: Path) -> None:
    private_path = tmp_path / "private.pem"
    private_path.write_bytes(b"old")
    private_path.chmod(0o644)

    generate_keypair(private_path, tmp_path / "public.pem")

    assert stat.S_IMODE(private_path.stat().st_mode) == 0o600


def test_sign_verify_round_trip(tmp_path: Path) -> None:
    private_path, public_path = _keypair(tmp_path)
    blob = b'{"hello": "world"}'

    signature = sign_blob(blob, private_path.read_bytes())

    assert isinstance(signature, str)
    base64.b64decode(signature, validate=True)
    assert verify_blob(blob, signature, public_path.read_bytes()) is None


def test_verify_with_wrong_key(tmp_path: Path) -> None:
    private_path, _ = _keypair(tmp_path, "signer")
    _, other_public = _keypair(tmp_path, "other")
    blob = b"release record"

    signature = sign_blob(blob, private_path.read_bytes())

    with pytest.raises(SignatureError):
        verify_blob(blob, signature, other_public.read_bytes())


def test_verify_detects_tampered_blob(tmp_path: Path) -> None:
    private_path, public_path = _keypair(tmp_path)
    blob = bytearray(b"release record")
    signature = sign_blob(bytes(blob), private_path.read_bytes())
    blob[0] ^= 0x01

    with pytest.raises(SignatureError):
        verify_blob(bytes(blob), signature, public_path.read_bytes())


@pytest.mark.parametrize(
    "signature",
    [
        "not base64!",
        base64.b64encode(b"not a DER signature").decode("ascii"),
        "",
    ],
)
def test_verify_rejects_garbage_signature(tmp_path: Path, signature: str) -> None:
    _, public_path = _keypair(tmp_path)

    with pytest.raises(SignatureError):
        verify_blob(b"blob", signature, public_path.read_bytes())


def test_verify_rejects_garbage_public_key(tmp_path: Path) -> None:
    with pytest.raises(SignatureError):
        verify_blob(b"blob", "AAAA", b"not a PEM key")


def test_verify_release_selects_the_signer(tmp_path: Path) -> None:
    _, alice_public = _keypair(tmp_path, "alice")
    bob_private, bob_public = _keypair(tmp_path, "bob")
    record_json = _record_json()
    signature = sign_blob(record_json, bob_private.read_bytes())
    signers = [
        TrustedSigner("alice", alice_public.read_bytes()),
        TrustedSigner("bob", bob_public.read_bytes()),
    ]

    # The first signer's key does not verify, but the second's does.
    assert verify_release(record_json, signature, signers) == "bob"


def test_verify_release_rejects_untrusted_signer(tmp_path: Path) -> None:
    _, alice_public = _keypair(tmp_path, "alice")
    mallory_private, _ = _keypair(tmp_path, "mallory")
    record_json = _record_json()
    signature = sign_blob(record_json, mallory_private.read_bytes())
    signers = [TrustedSigner("alice", alice_public.read_bytes())]

    with pytest.raises(SignatureError, match="alice"):
        verify_release(record_json, signature, signers)


def test_verify_release_with_no_signers() -> None:
    with pytest.raises(SignatureError, match="none"):
        verify_release(_record_json(), "AAAA", [])


def test_verify_release_rejects_tampered_record(tmp_path: Path) -> None:
    private_path, public_path = _keypair(tmp_path)
    record_json = bytearray(_record_json())
    signature = sign_blob(bytes(record_json), private_path.read_bytes())
    record_json[-1] ^= 0x01
    signers = [TrustedSigner("ci", public_path.read_bytes())]

    # The signature check fails first, so the malformed JSON is never parsed.
    with pytest.raises(SignatureError):
        verify_release(bytes(record_json), signature, signers)


def test_verify_release_parses_after_verifying(tmp_path: Path) -> None:
    private_path, public_path = _keypair(tmp_path)
    signers = [TrustedSigner("ci", public_path.read_bytes())]
    valid = _record_json()

    assert (
        verify_release(valid, sign_blob(valid, private_path.read_bytes()), signers)
        == "ci"
    )

    invalid = b"this is not a release record"
    with pytest.raises(ReleaseError):
        verify_release(invalid, sign_blob(invalid, private_path.read_bytes()), signers)


def test_signature_covers_the_source(tmp_path: Path) -> None:
    """A signed record whose source is changed no longer verifies."""
    private_path, public_path = _keypair(tmp_path)
    signers = [TrustedSigner("ci", public_path.read_bytes())]
    signed = _record_json("https://git.example.com/acme/eval-steps")
    signature = sign_blob(signed, private_path.read_bytes())
    moved = _record_json("https://git.example.com/community/eval-steps")

    assert verify_release(signed, signature, signers) == "ci"
    with pytest.raises(SignatureError):
        verify_release(moved, signature, signers)


def test_verify_release_accepts_a_signed_v1_record(tmp_path: Path) -> None:
    """Signing does not look at the schema; the server's policy refuses v1."""
    private_path, public_path = _keypair(tmp_path)
    signers = [TrustedSigner("ci", public_path.read_bytes())]
    v1 = _record_json(source="")
    assert b"gb-release-record/v1" in v1

    assert verify_release(v1, sign_blob(v1, private_path.read_bytes()), signers) == "ci"
