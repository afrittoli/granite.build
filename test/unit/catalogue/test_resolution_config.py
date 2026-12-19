#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""``pypi+https://`` and ``oci://`` pins in a space.yaml, and their settings."""

import pytest
from pydantic import ValidationError

from gbserver.catalogue import CatalogueEntry, CatalogueError, parse_catalogue_entries
from gbserver.catalogue.config import parse_bundle_uri
from gbserver.types.deployment import (
    CatalogueRecordSourcesConfig,
    GitApprovalSource,
    OciApprovalSource,
)

COMMIT = "a" * 40
DIGEST = "sha256:" + "b" * 64
PYPI = "pypi+https://pypi.example.com/simple/gb-catalogue-acme==1.2.0"
OCI = f"oci://registry.example.com:5000/acme/eval-steps@{DIGEST}"


def _parse(**entry):
    values = {"name": "acme", "version": "1.2.0", "commit": COMMIT, **entry}
    return parse_catalogue_entries([values])[0]


def _reason(**entry) -> str:
    with pytest.raises(CatalogueError) as err:
        _parse(**entry)
    return err.value.reason


def test_pypi_pin():
    entry = _parse(uri=PYPI, digest=DIGEST)
    assert entry.scheme == "pypi"
    assert (
        entry.identity_uri == "pypi+https://pypi.example.com/simple/gb-catalogue-acme"
    )
    assert entry.pin_digest == DIGEST
    pin = parse_bundle_uri(entry.uri)
    assert pin.base_url == "https://pypi.example.com/simple"
    assert pin.name == "gb-catalogue-acme" and pin.version == "1.2.0"
    assert pin.host == "pypi.example.com"


def test_pypi_http_only_for_localhost():
    local = "pypi+http://127.0.0.1:8082/simple/gb-catalogue-acme==1.2.0"
    assert parse_bundle_uri(local).base_url == "http://127.0.0.1:8082/simple"
    assert parse_bundle_uri(local.replace("127.0.0.1", "localhost")).host == (
        "localhost"
    )
    assert _reason(
        uri="pypi+http://pypi.example.com/simple/gb-catalogue-acme==1.2.0",
        digest=DIGEST,
    ) == ("pypi+http is allowed only for localhost and 127.0.0.1")


def test_pypi_needs_digest():
    assert _reason(uri=PYPI) == "a pypi catalogue must pin digest, the wheel's sha256"


def test_pypi_version_must_equal_the_uri_version():
    assert _reason(uri=PYPI, digest=DIGEST, version="1.2.1") == (
        "version 1.2.1 differs from the uri's version 1.2.0"
    )


def test_pypi_uri_needs_a_version():
    assert "must end in <package>==<version>" in _reason(
        uri="pypi+https://pypi.example.com/simple/gb-catalogue-acme", digest=DIGEST
    )


def test_pypi_commit_stays_required():
    assert "must pin both version and commit" in _reason(
        uri=PYPI, digest=DIGEST, commit=""
    )


def test_pypi_refuses_user_information():
    assert "user information" in _reason(
        uri="pypi+https://u:p@pypi.example.com/simple/gb-catalogue-acme==1.2.0",
        digest=DIGEST,
    )


def test_oci_pin():
    entry = _parse(uri=OCI)
    assert entry.scheme == "oci"
    assert entry.identity_uri == "oci://registry.example.com:5000/acme/eval-steps"
    assert entry.pin_digest == DIGEST
    pin = parse_bundle_uri(entry.uri)
    assert pin.base_url == "https://registry.example.com:5000"
    assert pin.name == "acme/eval-steps" and pin.digest == DIGEST


def test_oci_loopback_registry_is_plain_http():
    pin = parse_bundle_uri(f"oci://127.0.0.1:5002/acme/eval-steps@{DIGEST}")
    assert pin.base_url == "http://127.0.0.1:5002"


@pytest.mark.parametrize(
    "uri",
    [
        "oci://registry.example.com/acme/eval-steps:1.2.0",
        "oci://registry.example.com/acme/eval-steps",
        "oci://registry.example.com/acme/eval-steps@1.2.0",
    ],
)
def test_oci_tag_or_no_digest_is_refused(uri):
    assert _reason(uri=uri) == "an oci catalogue must be pinned by digest"


def test_oci_entry_digest_must_match():
    assert _parse(uri=OCI, digest=DIGEST).pin_digest == DIGEST
    other = "sha256:" + "c" * 64
    assert _reason(uri=OCI, digest=other) == (
        f"digest {other} differs from the uri's digest {DIGEST}"
    )


def test_digest_format():
    assert "digest must be sha256:" in _reason(uri=OCI, digest="sha256:XYZ")


def test_git_pin_identity_is_its_uri():
    entry = _parse(uri="git+https://github.com/acme/eval-steps")
    assert entry.scheme == "git"
    assert entry.identity_uri == entry.uri
    assert entry.pin_digest == ""


def test_file_scheme():
    entry = CatalogueEntry(name="live", uri="file:///tmp/catalogue")
    assert entry.scheme == "file" and entry.identity_uri == entry.uri


def test_approval_source_union():
    config = CatalogueRecordSourcesConfig.model_validate(
        {
            "uri": "oci://registry.example.com/acme/eval-steps",
            "approval_sources": [
                {"kind": "git", "uri": "git+https://git.example.com/sec/approvals"},
                {
                    "kind": "oci",
                    "registry": "https://registry.example.com",
                    "repository": "security/approvals",
                },
            ],
        }
    )
    git_source, oci_source = config.approval_sources
    assert isinstance(git_source, GitApprovalSource)
    assert isinstance(oci_source, OciApprovalSource)
    with pytest.raises(ValidationError):
        CatalogueRecordSourcesConfig.model_validate(
            {"uri": "x", "approval_sources": [{"kind": "s3", "uri": "s3://x"}]}
        )


@pytest.mark.parametrize(
    "uri",
    [
        "pypi+https://idx.example/simple/gb-catalogue-core==1.0.0/../gb-catalogue-acme==1.0.0",
        "pypi+https://idx.example/simple/./gb-catalogue-acme==1.0.0",
        "pypi+https://idx.example/simple//gb-catalogue-acme==1.0.0",
        "pypi+https://idx.example/simple%2f..%2fother/gb-catalogue-acme==1.0.0",
        "pypi+https://idx.example/x==1/gb-catalogue-acme==1.0.0",
        f"oci://registry.example.com/acme/../other/eval-steps@{DIGEST}",
        f"oci://registry.example.com/acme/%2e%2e/eval-steps@{DIGEST}",
    ],
)
def test_dot_segments_encodings_and_stray_equals_are_refused(uri):
    with pytest.raises(ValueError):
        parse_bundle_uri(uri)


def test_identity_uri_is_rebuilt_from_the_parsed_parts():
    entry = _parse(
        uri="pypi+https://PyPI.Example.com:443/simple/gb-catalogue-acme==1.2.0",
        digest=DIGEST,
    )
    assert entry.identity_uri == (
        "pypi+https://pypi.example.com:443/simple/gb-catalogue-acme"
    )
    assert _parse(uri=OCI).identity_uri == (
        "oci://registry.example.com:5000/acme/eval-steps"
    )
