#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Keyed signatures for catalogue release records.

The signature format is the one ``cosign sign-blob --key`` produces and
``cosign verify-blob --key`` accepts: an ECDSA P-256 signature with SHA-256
over the blob bytes, ASN.1 DER encoded, then base64 encoded.  Keys are PEM:
PKCS#8 for the private key, SubjectPublicKeyInfo for the public key.

Verification is fail-closed: :func:`verify_blob` returns None or raises
:class:`SignatureError`, and :func:`verify_release` only parses the record
after a trusted signer's key has verified its bytes.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from gbcommon.catalogue.release import ReleaseRecord


class SignatureError(ValueError):
    """Raised when a signature cannot be produced or verified."""


#: The textual form of a fingerprint :func:`public_key_fingerprint`
#: produces: 64 lowercase hex characters.  Shared by every place that
#: validates a fingerprint, so a configured or signed fingerprint always
#: matches the format the signer's side produces.
FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class TrustedSigner:
    """A signer the release policy trusts.

    Attributes:
        name: The signer's name, returned by :func:`verify_release`.
        public_key_pem: The PEM encoded SubjectPublicKeyInfo public key.
    """

    name: str
    public_key_pem: bytes


def generate_keypair(private_path: Path, public_path: Path) -> None:
    """Generate an unencrypted ECDSA P-256 key pair as PEM files.

    The private key is written as PKCS#8 with mode 0600; the public key is
    written as SubjectPublicKeyInfo.

    Args:
        private_path: Where to write the private key PEM.
        public_path: Where to write the public key PEM.
    """
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    private_path = Path(private_path)
    public_path = Path(public_path)
    private_path.parent.mkdir(parents=True, exist_ok=True)
    public_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(private_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        # os.open's mode only applies when the file is created; fchmod also
        # tightens an existing file that was created with a looser mode.
        os.fchmod(stream.fileno(), 0o600)
        stream.write(private_pem)
    public_path.write_bytes(public_pem)


def _load_private_key(private_key_pem: bytes) -> ec.EllipticCurvePrivateKey:
    """Load a PEM private key, requiring an ECDSA P-256 key.

    Args:
        private_key_pem: The PEM encoded private key.

    Returns:
        The private key.

    Raises:
        SignatureError: If the PEM is malformed or the key is not ECDSA P-256.
    """
    try:
        private_key = serialization.load_pem_private_key(private_key_pem, password=None)
    except (TypeError, ValueError, UnsupportedAlgorithm) as exc:
        raise SignatureError(f"cannot load private key: {exc}") from exc
    if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(
        private_key.curve, ec.SECP256R1
    ):
        raise SignatureError("private key must be an ECDSA P-256 key")
    return private_key


def _load_public_key(public_key_pem: bytes) -> ec.EllipticCurvePublicKey:
    """Load a PEM public key, requiring an ECDSA P-256 key.

    Args:
        public_key_pem: The PEM encoded public key.

    Returns:
        The public key.

    Raises:
        SignatureError: If the PEM is malformed or the key is not ECDSA P-256.
    """
    try:
        public_key = serialization.load_pem_public_key(public_key_pem)
    except (TypeError, ValueError, UnsupportedAlgorithm) as exc:
        raise SignatureError(f"cannot load public key: {exc}") from exc
    if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(
        public_key.curve, ec.SECP256R1
    ):
        raise SignatureError("public key must be an ECDSA P-256 key")
    return public_key


def public_key_fingerprint(public_key_pem: bytes) -> str:
    """The hex sha256 of a PEM public key's SubjectPublicKeyInfo DER encoding.

    Two PEM files of the same key (different line wrapping, say) have the
    same fingerprint.

    Raises:
        SignatureError: If the PEM is malformed or the key is not ECDSA P-256.
    """
    der = _load_public_key(public_key_pem).public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return hashlib.sha256(der).hexdigest()


def sign_blob(blob: bytes, private_key_pem: bytes) -> str:
    """Sign ``blob`` and return the base64 encoded DER signature.

    Args:
        blob: The bytes to sign.
        private_key_pem: The PEM encoded PKCS#8 ECDSA P-256 private key.

    Returns:
        The base64 encoded signature, as ``cosign sign-blob --key`` writes it.

    Raises:
        SignatureError: If the key cannot be loaded or is not ECDSA P-256.
    """
    private_key = _load_private_key(private_key_pem)
    try:
        signature = private_key.sign(blob, ec.ECDSA(hashes.SHA256()))
    except (TypeError, ValueError) as exc:
        raise SignatureError(f"cannot sign blob: {exc}") from exc
    return base64.b64encode(signature).decode("ascii")


def verify_blob(blob: bytes, signature_b64: str, public_key_pem: bytes) -> None:
    """Verify a base64 encoded DER signature over ``blob``.

    Args:
        blob: The signed bytes.
        signature_b64: The base64 encoded signature.
        public_key_pem: The PEM encoded SubjectPublicKeyInfo public key.

    Raises:
        SignatureError: On any failure: malformed base64, malformed key, a
            key of the wrong type, or a signature that does not verify.
            This function never returns False.
    """
    if isinstance(signature_b64, str):
        # Base64 written by other tools may be wrapped in whitespace.
        encoded = "".join(signature_b64.split())
    elif isinstance(signature_b64, bytes):
        encoded = b"".join(signature_b64.split())
    else:
        raise SignatureError("signature must be a base64 string")
    try:
        signature = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise SignatureError(f"signature is not valid base64: {exc}") from exc
    public_key = _load_public_key(public_key_pem)
    try:
        public_key.verify(signature, blob, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise SignatureError("signature verification failed") from exc
    except (TypeError, ValueError, UnsupportedAlgorithm) as exc:
        raise SignatureError(f"signature verification failed: {exc}") from exc


def verify_release(
    record_json: bytes,
    signature_b64: str,
    signers: Sequence[TrustedSigner],
) -> str:
    """Verify a signed release record against a set of trusted signers.

    Tries each signer in order.  The record is parsed only after a signer's
    key verifies the bytes, so unauthenticated input never reaches the JSON
    parser.  If a key verifies but the record itself is malformed, the
    :class:`ReleaseError` from :meth:`ReleaseRecord.from_json` propagates.

    Args:
        record_json: The canonical JSON bytes that were signed.
        signature_b64: The base64 encoded signature over ``record_json``.
        signers: The trusted signers, in preference order.

    Returns:
        The name of the first signer whose key verifies.

    Raises:
        SignatureError: If no trusted signer's key verifies; the message
            lists the signers tried.
        ReleaseError: If a signature verifies but the record is malformed.
    """
    trusted = list(signers)
    for signer in trusted:
        try:
            verify_blob(record_json, signature_b64, signer.public_key_pem)
        except SignatureError:
            continue
        ReleaseRecord.from_json(record_json)
        return signer.name
    tried = ", ".join(signer.name for signer in trusted) or "(none)"
    raise SignatureError(
        f"no trusted signer verified the release record; tried: {tried}"
    )
