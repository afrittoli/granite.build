#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Signed approvals of catalogue releases.

An approval says that a second party (an organisation's security team, say)
accepts one release: it names the catalogue, version and commit of a release
record, and the sha256 of the exact signed record bytes.  It is canonical
JSON, signed like a release record (:mod:`gbcommon.catalogue.signing`), and
must be signed by a key other than the one that signed the release.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from gbcommon.catalogue.release import ReleaseError, ReleaseRecord
from gbcommon.catalogue.signing import (
    SignatureError,
    TrustedSigner,
    public_key_fingerprint,
    verify_blob,
)

APPROVAL_SCHEMA = "gb-approval/v1"

_APPROVAL_KEYS = frozenset(
    {"schema", "catalogue", "version", "commit", "record_sha256", "approved_by"}
)
_CATALOGUE_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


class ApprovalError(ValueError):
    """An approval is malformed or does not verify."""


@dataclass(frozen=True)
class ApprovalRecord:
    """The approval of one release.

    Attributes:
        catalogue: The release record's ``catalogue``, never a space's local
            name for the catalogue.
        version: The approved version.
        commit: The approved commit.
        record_sha256: The hex sha256 of the exact signed release record bytes.
        approved_by: Who approved, informational only: lineage names the
            approver whose key verified the approval.
    """

    catalogue: str
    version: str
    commit: str
    record_sha256: str
    approved_by: str

    def to_canonical_json(self) -> bytes:
        """The canonical JSON encoding: sorted keys, compact, with ``schema``."""
        return json.dumps(
            {
                "schema": APPROVAL_SCHEMA,
                "catalogue": self.catalogue,
                "version": self.version,
                "commit": self.commit,
                "record_sha256": self.record_sha256,
                "approved_by": self.approved_by,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")

    @classmethod
    def from_json(cls, data: bytes) -> ApprovalRecord:
        """Parse and validate an approval; unknown and missing keys are refused.

        Raises:
            ApprovalError: If the bytes are not a valid approval.
        """
        try:
            obj = json.loads(bytes(data).decode("utf-8"))
        except (TypeError, UnicodeDecodeError, ValueError) as exc:
            raise ApprovalError(f"approval is not valid JSON: {exc}") from exc
        if not isinstance(obj, dict):
            raise ApprovalError("approval: expected a JSON object")
        unknown = set(obj) - _APPROVAL_KEYS
        if unknown:
            raise ApprovalError(
                f"approval: unknown key {sorted(unknown, key=str)[0]!r}"
            )
        missing = _APPROVAL_KEYS - set(obj)
        if missing:
            raise ApprovalError(f"approval: missing key {sorted(missing)[0]!r}")
        if obj["schema"] != APPROVAL_SCHEMA:
            raise ApprovalError(f"approval: schema must be {APPROVAL_SCHEMA!r}")
        checks = (
            ("catalogue", _CATALOGUE_RE, "must match [a-z0-9][a-z0-9-]*"),
            ("version", _VERSION_RE, "must be MAJOR.MINOR.PATCH"),
            ("commit", _COMMIT_RE, "must be 40 lowercase hex characters"),
            ("record_sha256", _SHA256_RE, "must be 64 lowercase hex characters"),
        )
        for key, pattern, rule in checks:
            value = obj[key]
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise ApprovalError(f"approval: {key}: {rule}")
        approved_by = obj["approved_by"]
        if not isinstance(approved_by, str) or not approved_by.strip():
            raise ApprovalError("approval: approved_by: must be a non-empty string")
        return cls(
            catalogue=obj["catalogue"],
            version=obj["version"],
            commit=obj["commit"],
            record_sha256=obj["record_sha256"],
            approved_by=approved_by,
        )


def build_approval(record_json: bytes, approved_by: str) -> ApprovalRecord:
    """The approval of the release record ``record_json``.

    Args:
        record_json: The exact signed release record bytes.
        approved_by: Who approves (informational).

    Raises:
        ApprovalError: If the record is malformed or ``approved_by`` is empty.
    """
    try:
        record = ReleaseRecord.from_json(record_json)
    except ReleaseError as exc:
        raise ApprovalError(str(exc)) from exc
    if not approved_by or not approved_by.strip():
        raise ApprovalError("approved_by must be a non-empty string")
    return ApprovalRecord(
        catalogue=record.catalogue,
        version=record.version,
        commit=record.commit,
        record_sha256=hashlib.sha256(bytes(record_json)).hexdigest(),
        approved_by=approved_by,
    )


def verify_approval(
    approval_json: bytes,
    signature_b64: str,
    record_json: bytes,
    approvers: Sequence[TrustedSigner],
    release_signer_pem: bytes,
) -> str:
    """Verify an approval of a release record; return the approver's name.

    Checks, in order: the signature verifies under one of ``approvers`` (the
    approval is parsed only after a key verifies it); catalogue, version and
    commit equal the release record's; ``record_sha256`` is the sha256 of
    ``record_json``; the approver's key is not the key that verified the
    release.

    Args:
        approval_json: The signed approval bytes.
        signature_b64: The base64 signature over ``approval_json``.
        record_json: The exact signed release record bytes.
        approvers: The trusted approvers, in preference order.
        release_signer_pem: The public key that verified the release record.

    Raises:
        ApprovalError: If any check fails.
    """
    approver = None
    for candidate in approvers:
        try:
            verify_blob(approval_json, signature_b64, candidate.public_key_pem)
        except SignatureError:
            continue
        approver = candidate
        break
    if approver is None:
        tried = ", ".join(a.name for a in approvers) or "(none)"
        raise ApprovalError(
            f"no trusted approver verified the approval; tried: {tried}"
        )
    approval = ApprovalRecord.from_json(approval_json)
    try:
        record = ReleaseRecord.from_json(record_json)
    except ReleaseError as exc:
        raise ApprovalError(f"unreadable release record: {exc}") from exc
    for key in ("catalogue", "version", "commit"):
        approved, released = getattr(approval, key), getattr(record, key)
        if approved != released:
            raise ApprovalError(
                f"the approval is for {key} {approved}, the release record "
                f"names {released}"
            )
    digest = hashlib.sha256(bytes(record_json)).hexdigest()
    if approval.record_sha256 != digest:
        raise ApprovalError(
            f"the approval is for release record sha256 {approval.record_sha256}, "
            f"not {digest}"
        )
    try:
        same = public_key_fingerprint(approver.public_key_pem) == (
            public_key_fingerprint(release_signer_pem)
        )
    except SignatureError as exc:
        raise ApprovalError(str(exc)) from exc
    if same:
        raise ApprovalError(
            "the approval is signed with the release signer's key; a second key "
            "is required"
        )
    return approver.name
