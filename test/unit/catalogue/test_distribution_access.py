#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for HTTP access, pinned wheel hashes and OCI referrers in
:mod:`gbcommon.catalogue.distribution`.

Registries are in-process fakes (:mod:`libgbtest.oci`); the simple index is
a server on ``127.0.0.1:0`` (:mod:`libgbtest.pypi`).  The demo-gated test at
the end talks to the local zot on ``127.0.0.1:5002`` only with
``GB_DEMO_REGISTRIES=1``.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest
import yaml
from libgbtest.oci import FakeRegistry, serve
from libgbtest.pypi import PyPIServer

import gbcommon.catalogue.distribution as distribution
from gbcommon.catalogue.distribution import (
    APPROVAL_MEDIA_TYPE,
    INDEX_MEDIA_TYPE,
    RECORD_MEDIA_TYPE,
    DistributionError,
    HttpAccess,
    build_oci_layout,
    build_wheel,
    copy_oci,
    fetch_wheel,
    list_referrers,
    publish_wheel,
    pull_oci,
    pull_referrer,
    push_oci,
    push_referrer,
)
from gbcommon.catalogue.release import (
    ReleaseRecord,
    build_release_record,
    verify_tree,
)
from gbcommon.catalogue.signing import (
    TrustedSigner,
    generate_keypair,
    sign_blob,
    verify_release,
)

_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_REGISTRY = "https://registry.example"
_PACKAGE = "gb-catalogue-acme-eval"


# ---------------------------------------------------------------------------
# Helpers


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep requests to the loopback index away from any configured proxy."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _catalogue(root: Path, version: str = "1.2.0") -> Path:
    """Create a small catalogue tree with one step."""
    _write(
        root / "catalogue.yaml",
        yaml.safe_dump({"name": "acme-eval", "version": version}, sort_keys=False),
    )
    _write(
        root / "eval" / "toy" / "definition.yaml",
        yaml.safe_dump(
            {
                "name": "eval/toy",
                "major": 1,
                "description": "A test step.",
                "config": {"type": "object"},
            },
            sort_keys=False,
        ),
    )
    _write(root / "eval" / "toy" / "main.py", "print('hello')\n")
    return root


class _Release:
    """A signed release of a small catalogue."""

    def __init__(self, tmp_path: Path, version: str = "1.2.0") -> None:
        self.root = _catalogue(tmp_path / "catalogue", version)
        keys = tmp_path / "keys"
        keys.mkdir()
        generate_keypair(keys / "private.pem", keys / "public.pem")
        self.private_pem = (keys / "private.pem").read_bytes()
        self.public_pem = (keys / "public.pem").read_bytes()
        self.record = build_release_record(self.root, _COMMIT)
        self.record_json = self.record.to_canonical_json()
        self.signature = sign_blob(self.record_json, self.private_pem)
        self.tmp_path = tmp_path

    def layout(self, name: str = "layout", tree_only: bool = False) -> Path:
        return build_oci_layout(
            self.root,
            self.record_json,
            self.signature,
            self.tmp_path / name,
            tree_only=tree_only,
        )

    def verify(self, record_json: bytes, signature: str) -> str:
        return verify_release(
            record_json, signature, [TrustedSigner("test-ci", self.public_pem)]
        )


@pytest.fixture()
def release(tmp_path: Path) -> _Release:
    return _Release(tmp_path)


def _authorization_headers(entries: list) -> list[str]:
    return [
        value
        for _method, _url, headers in entries
        for key, value in headers.items()
        if key.lower() == "authorization"
    ]


# ---------------------------------------------------------------------------
# Basic and Bearer auth


def test_basic_challenge_is_answered_once(
    release: _Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(auth="basic", username="ci", password="s3cret")
    serve(monkeypatch, registry)
    access = HttpAccess(username="ci", password="s3cret")

    digest = push_oci(release.layout(), _REGISTRY, "acme/eval", "1.2.0", access=access)
    bundle = pull_oci(_REGISTRY, "acme/eval", digest, tmp_path / "pull", access=access)

    assert bundle.record_json == release.record_json
    # Each request is sent anonymously first, then once with basic auth.
    first_method, first_url, first_headers = registry.log[0]
    assert first_method == "HEAD"
    assert "Authorization" not in first_headers
    assert registry.log[1][1] == first_url
    assert registry.log[1][2]["Authorization"].startswith("Basic ")


def test_basic_auth_without_credentials_fails(
    release: _Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(auth="basic", username="ci", password="s3cret")
    serve(monkeypatch, registry)

    with pytest.raises(DistributionError, match="HTTP 401"):
        push_oci(release.layout(), _REGISTRY, "acme/eval", "1.2.0")


def test_wrong_basic_credentials_are_tried_once(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(auth="basic", username="ci", password="s3cret")
    serve(monkeypatch, registry)

    with pytest.raises(DistributionError, match="HTTP 401") as caught:
        push_oci(
            release.layout(),
            _REGISTRY,
            "acme/eval",
            "1.2.0",
            access=HttpAccess(username="ci", password="wrong"),
        )

    assert len(registry.log) == 2
    assert "wrong" not in str(caught.value)


def test_bearer_token_exchange_with_basic_auth_at_the_realm(
    release: _Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(auth="bearer", username="ci", password="s3cret")
    serve(monkeypatch, registry)
    access = HttpAccess(username="ci", password="s3cret")

    digest = push_oci(release.layout(), _REGISTRY, "acme/eval", "1.2.0", access=access)
    bundle = pull_oci(_REGISTRY, "acme/eval", digest, tmp_path / "pull", access=access)

    assert bundle.record_json == release.record_json
    token_requests = registry.requests_to("https://auth.example/")
    scopes = [url.split("scope=", 1)[1] for _m, url, _h in token_requests]
    assert "repository%3Aacme%2Feval%3Apull%2Cpush" in scopes
    assert "repository%3Aacme%2Feval%3Apull" in scopes
    assert all(
        headers["Authorization"].startswith("Basic ")
        for _m, _u, headers in token_requests
    )
    # Tokens are cached per scope: one exchange for push, one for pull.
    assert len(token_requests) == 2
    registry_auth = _authorization_headers(registry.requests_to(_REGISTRY))
    assert registry_auth and all(v.startswith("Bearer ") for v in registry_auth)


def test_anonymous_bearer_token_for_pull(
    release: _Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(
        auth="bearer", username="ci", password="s3cret", anonymous_pull=True
    )
    serve(monkeypatch, registry)
    digest = push_oci(
        release.layout(),
        _REGISTRY,
        "acme/eval",
        "1.2.0",
        access=HttpAccess(username="ci", password="s3cret"),
    )
    registry.log.clear()

    bundle = pull_oci(_REGISTRY, "acme/eval", digest, tmp_path / "pull")

    assert bundle.record_json == release.record_json
    token_requests = registry.requests_to("https://auth.example/")
    assert token_requests
    assert not _authorization_headers(token_requests)


def test_bearer_refused_token_is_not_retried(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(auth="bearer", username="ci", password="s3cret")
    serve(monkeypatch, registry)

    with pytest.raises(DistributionError, match="token request to auth.example"):
        push_oci(
            release.layout(),
            _REGISTRY,
            "acme/eval",
            "1.2.0",
            access=HttpAccess(username="ci", password="wrong"),
        )

    assert len(registry.requests_to("https://auth.example/")) == 1


def test_pypi_basic_auth(tmp_path: Path, release: _Release) -> None:
    wheel = build_wheel(
        release.root, release.record_json, release.signature, tmp_path / "dist"
    )
    with PyPIServer(tmp_path / "dist", username="ci", password="s3cret") as index:
        with pytest.raises(DistributionError, match="HTTP 401"):
            fetch_wheel(index.simple_url, _PACKAGE, "1.2.0", tmp_path / "anon")
        fetched = fetch_wheel(
            index.simple_url,
            _PACKAGE,
            "1.2.0",
            tmp_path / "fetched",
            access=HttpAccess(username="ci", password="s3cret"),
        )

    assert fetched.read_bytes() == wheel.read_bytes()


def test_http_access_repr_hides_secrets() -> None:
    text = repr(HttpAccess(username="ci", password="s3cret", bearer="t0ken"))
    assert "s3cret" not in text
    assert "t0ken" not in text


# ---------------------------------------------------------------------------
# Redirects and host limits


def test_no_credentials_to_a_redirect_host(
    release: _Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(
        auth="basic",
        username="ci",
        password="s3cret",
        blob_host="https://blobs.example",
    )
    serve(monkeypatch, registry)
    access = HttpAccess(username="ci", password="s3cret")
    digest = push_oci(release.layout(), _REGISTRY, "acme/eval", "1.2.0", access=access)

    bundle = pull_oci(_REGISTRY, "acme/eval", digest, tmp_path / "pull", access=access)

    assert bundle.record_json == release.record_json
    blob_requests = registry.requests_to("https://blobs.example/")
    assert blob_requests
    assert not _authorization_headers(blob_requests)


def test_no_credentials_to_a_wheel_link_on_another_host(
    tmp_path: Path, release: _Release
) -> None:
    wheel = build_wheel(
        release.root, release.record_json, release.signature, tmp_path / "dist"
    )
    with PyPIServer(tmp_path / "files") as files:
        files.extra_files[f"/files/{wheel.name}"] = wheel.read_bytes()
        link = f"{files.url.replace('127.0.0.1', 'localhost')}/files/{wheel.name}"
        with PyPIServer(tmp_path / "empty", extra_links={_PACKAGE: [link]}) as index:
            fetch_wheel(
                index.simple_url,
                _PACKAGE,
                "1.2.0",
                tmp_path / "fetched",
                access=HttpAccess(bearer="t0ken"),
            )
            index_auth = [auth for _path, auth in index.requests]

    # The bearer goes to the index with the first request, never to the
    # host the wheel link names.
    assert index_auth == ["Bearer t0ken"]
    assert files.requests == [(f"/files/{wheel.name}", "")]


def test_disallowed_redirect_host(
    release: _Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(blob_host="https://blobs.example")
    serve(monkeypatch, registry)
    digest = push_oci(release.layout(), _REGISTRY, "acme/eval", "1.2.0")
    registry.log.clear()

    with pytest.raises(
        DistributionError, match="redirect to host blobs.example is not allowed"
    ):
        pull_oci(
            _REGISTRY,
            "acme/eval",
            digest,
            tmp_path / "pull",
            access=HttpAccess(allowed_hosts=frozenset({"registry.example"})),
        )

    assert not registry.requests_to("https://blobs.example/")


def test_disallowed_realm_host(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(auth="bearer", username="ci", password="s3cret")
    serve(monkeypatch, registry)

    with pytest.raises(
        DistributionError, match="token realm host auth.example is not allowed"
    ):
        push_oci(
            release.layout(),
            _REGISTRY,
            "acme/eval",
            "1.2.0",
            access=HttpAccess(
                username="ci",
                password="s3cret",
                allowed_hosts=frozenset({"registry.example"}),
            ),
        )

    assert not registry.requests_to("https://auth.example/")


def test_realm_must_be_https_or_local(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(
        auth="bearer", username="ci", password="s3cret", realm="http://auth.example"
    )
    serve(monkeypatch, registry)

    with pytest.raises(DistributionError, match="invalid token realm"):
        push_oci(
            release.layout(),
            _REGISTRY,
            "acme/eval",
            "1.2.0",
            access=HttpAccess(username="ci", password="s3cret"),
        )


def test_disallowed_service_host_is_refused_before_any_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_request(*args: object, **kwargs: object) -> None:
        raise AssertionError("no request expected")

    monkeypatch.setattr(distribution.requests, "Session", no_request)
    with pytest.raises(DistributionError, match="host registry.example is not allowed"):
        pull_oci(
            _REGISTRY,
            "acme/eval",
            "1.2.0",
            tmp_path,
            access=HttpAccess(allowed_hosts=frozenset({"other.example"})),
        )


# ---------------------------------------------------------------------------
# Pinned wheel hashes


@pytest.fixture()
def wheel(release: _Release, tmp_path: Path) -> Path:
    return build_wheel(
        release.root, release.record_json, release.signature, tmp_path / "dist"
    )


def test_expected_sha256_matches(wheel: Path, tmp_path: Path) -> None:
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    with PyPIServer(wheel.parent) as index:
        for pin in (digest, f"sha256:{digest}"):
            fetched = fetch_wheel(
                index.simple_url,
                _PACKAGE,
                "1.2.0",
                tmp_path / pin.replace(":", "-"),
                expected_sha256=pin,
            )
            assert fetched.read_bytes() == wheel.read_bytes()


def test_expected_sha256_mismatch(wheel: Path, tmp_path: Path) -> None:
    actual = hashlib.sha256(wheel.read_bytes()).hexdigest()
    pinned = "ab" * 32
    # Advertise no fragment so the link is not skipped before the download.
    with PyPIServer(wheel.parent, fragments={wheel.name: ""}) as index:
        with pytest.raises(DistributionError) as caught:
            fetch_wheel(
                index.simple_url,
                _PACKAGE,
                "1.2.0",
                tmp_path / "fetched",
                expected_sha256=pinned,
            )

    assert str(caught.value) == f"wheel sha256 is {actual}, pinned {pinned}"
    assert not (tmp_path / "fetched").exists()


def test_link_with_a_differing_fragment_is_skipped(wheel: Path, tmp_path: Path) -> None:
    good = wheel.read_bytes()
    evil = b"not the pinned wheel"
    evil_hash = hashlib.sha256(evil).hexdigest()
    evil_path = f"/alt/{wheel.name}"
    with PyPIServer(
        wheel.parent,
        extra_links={_PACKAGE: [f"{evil_path}#sha256={evil_hash}"]},
        extra_files={evil_path: evil},
    ) as index:
        fetched = fetch_wheel(
            index.simple_url,
            _PACKAGE,
            "1.2.0",
            tmp_path / "fetched",
            expected_sha256=hashlib.sha256(good).hexdigest(),
        )
        paths = [path for path, _auth in index.requests]

    assert fetched.read_bytes() == good
    assert evil_path not in paths


def test_every_link_with_a_differing_fragment_fails(
    wheel: Path, tmp_path: Path
) -> None:
    with PyPIServer(wheel.parent) as index:
        with pytest.raises(DistributionError, match="has the pinned sha256"):
            fetch_wheel(
                index.simple_url,
                _PACKAGE,
                "1.2.0",
                tmp_path / "fetched",
                expected_sha256="cd" * 32,
            )


def test_fragment_must_match_content_even_when_pin_matches_it(
    wheel: Path, tmp_path: Path
) -> None:
    lie = "ef" * 32
    with PyPIServer(wheel.parent, fragments={wheel.name: lie}) as index:
        with pytest.raises(DistributionError, match="sha256 mismatch"):
            fetch_wheel(
                index.simple_url,
                _PACKAGE,
                "1.2.0",
                tmp_path / "fetched",
                expected_sha256=lie,
            )


def test_expected_sha256_must_be_a_digest(wheel: Path, tmp_path: Path) -> None:
    with pytest.raises(DistributionError, match="expected_sha256"):
        fetch_wheel(
            "http://127.0.0.1:1/simple",
            _PACKAGE,
            "1.2.0",
            tmp_path,
            expected_sha256="sha256:nothex",
        )


# ---------------------------------------------------------------------------
# Referrers


def _push_with_referrers(
    release: _Release, registry_url: str = _REGISTRY
) -> tuple[str, str, str]:
    """Push the release and a record and an approval referrer to it."""
    digest = push_oci(release.layout(), registry_url, "acme/eval", "1.2.0")
    record_ref = push_referrer(
        registry_url,
        "acme/eval",
        digest,
        RECORD_MEDIA_TYPE,
        release.record_json,
        RECORD_MEDIA_TYPE,
        release.signature,
    )
    approval = b'{"schema":"gb-approval/v1"}'
    approval_ref = push_referrer(
        registry_url,
        "acme/eval",
        digest,
        APPROVAL_MEDIA_TYPE,
        approval,
        APPROVAL_MEDIA_TYPE,
        sign_blob(approval, release.private_pem),
    )
    return digest, record_ref, approval_ref


@pytest.mark.parametrize("referrers_api", [True, False], ids=["api", "tag"])
def test_push_list_pull_referrers(
    release: _Release, monkeypatch: pytest.MonkeyPatch, referrers_api: bool
) -> None:
    registry = FakeRegistry(referrers_api=referrers_api)
    serve(monkeypatch, registry)

    digest, record_ref, approval_ref = _push_with_referrers(release)

    records = list_referrers(_REGISTRY, "acme/eval", digest, RECORD_MEDIA_TYPE)
    approvals = list_referrers(_REGISTRY, "acme/eval", digest, APPROVAL_MEDIA_TYPE)
    assert [entry["digest"] for entry in records] == [record_ref]
    assert [entry["digest"] for entry in approvals] == [approval_ref]
    payload, signature = pull_referrer(
        _REGISTRY, "acme/eval", record_ref, RECORD_MEDIA_TYPE
    )
    assert payload == release.record_json
    assert release.verify(payload, signature) == "test-ci"

    tag = f"sha256-{digest.split(':', 1)[1]}"
    has_tag = ("acme/eval", tag) in registry.manifests
    assert has_tag is not referrers_api
    if not referrers_api:
        index = json.loads(registry.manifests[("acme/eval", tag)])
        assert index["mediaType"] == INDEX_MEDIA_TYPE
        assert {entry["digest"] for entry in index["manifests"]} == {
            record_ref,
            approval_ref,
        }
    manifest = json.loads(registry.manifests[("acme/eval", record_ref)])
    assert manifest["artifactType"] == RECORD_MEDIA_TYPE
    assert manifest["subject"]["digest"] == digest
    assert manifest["config"]["mediaType"] == "application/vnd.oci.empty.v1+json"


def test_list_referrers_without_any(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry(referrers_api=False)
    serve(monkeypatch, registry)
    digest = push_oci(release.layout(), _REGISTRY, "acme/eval", "1.2.0")

    assert list_referrers(_REGISTRY, "acme/eval", digest, RECORD_MEDIA_TYPE) == []


def test_list_referrers_keeps_at_most_sixteen(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    digest = push_oci(release.layout(), _REGISTRY, "acme/eval", "1.2.0")
    for number in range(20):
        payload = f'{{"n":{number}}}'.encode()
        push_referrer(
            _REGISTRY,
            "acme/eval",
            digest,
            APPROVAL_MEDIA_TYPE,
            payload,
            APPROVAL_MEDIA_TYPE,
            sign_blob(payload, release.private_pem),
        )

    found = list_referrers(_REGISTRY, "acme/eval", digest, APPROVAL_MEDIA_TYPE)
    assert len(found) == 16


def test_pull_referrer_rejects_tampered_payload(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    _digest, record_ref, _approval_ref = _push_with_referrers(release)
    manifest = json.loads(registry.manifests[("acme/eval", record_ref)])
    payload_digest = manifest["layers"][0]["digest"]
    registry.blobs[payload_digest] = b"x" * len(registry.blobs[payload_digest])

    with pytest.raises(DistributionError, match="does not match its digest"):
        pull_referrer(_REGISTRY, "acme/eval", record_ref)


def test_pull_referrer_checks_artifact_type(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(monkeypatch, FakeRegistry())
    _digest, record_ref, _approval_ref = _push_with_referrers(release)

    with pytest.raises(DistributionError, match="artifactType"):
        pull_referrer(_REGISTRY, "acme/eval", record_ref, APPROVAL_MEDIA_TYPE)


def test_referrer_layers_are_limited_to_one_mebibyte(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(monkeypatch, FakeRegistry())
    digest = push_oci(release.layout(), _REGISTRY, "acme/eval", "1.2.0")

    with pytest.raises(DistributionError, match="larger than 1 MiB"):
        push_referrer(
            _REGISTRY,
            "acme/eval",
            digest,
            APPROVAL_MEDIA_TYPE,
            b"x" * (1024 * 1024 + 1),
            APPROVAL_MEDIA_TYPE,
            "AAAA",
        )


def test_tree_only_artifact_with_release_referrer(
    release: _Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve(monkeypatch, FakeRegistry())
    digest = push_oci(release.layout(tree_only=True), _REGISTRY, "acme/eval", "1.2.0")
    push_referrer(
        _REGISTRY,
        "acme/eval",
        digest,
        RECORD_MEDIA_TYPE,
        release.record_json,
        RECORD_MEDIA_TYPE,
        release.signature,
    )

    bundle = pull_oci(_REGISTRY, "acme/eval", digest, tmp_path / "pull")
    assert bundle.record_json == b""
    assert bundle.signature == ""
    (referrer,) = list_referrers(_REGISTRY, "acme/eval", digest, RECORD_MEDIA_TYPE)
    record_json, signature = pull_referrer(
        _REGISTRY, "acme/eval", referrer["digest"], RECORD_MEDIA_TYPE
    )
    assert release.verify(record_json, signature) == "test-ci"
    verify_tree(bundle.tree, ReleaseRecord.from_json(record_json))


def test_copy_oci_with_referrers_keeps_digests(
    release: _Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FakeRegistry("https://source.example", referrers_api=True)
    mirror = FakeRegistry(
        "https://mirror.example",
        referrers_api=False,
        realm="https://auth.mirror.example",
    )
    serve(monkeypatch, source, mirror)
    digest, record_ref, approval_ref = _push_with_referrers(
        release, "https://source.example"
    )

    copied = copy_oci(
        "https://source.example",
        "acme/eval",
        digest,
        "https://mirror.example",
        "mirror/eval",
        "1.2.0",
        referrers=True,
    )

    assert copied == digest
    records = list_referrers(
        "https://mirror.example", "mirror/eval", digest, RECORD_MEDIA_TYPE
    )
    approvals = list_referrers(
        "https://mirror.example", "mirror/eval", digest, APPROVAL_MEDIA_TYPE
    )
    assert [entry["digest"] for entry in records] == [record_ref]
    assert [entry["digest"] for entry in approvals] == [approval_ref]
    record_json, signature = pull_referrer(
        "https://mirror.example", "mirror/eval", record_ref
    )
    assert release.verify(record_json, signature) == "test-ci"
    assert (
        pull_oci(
            "https://mirror.example", "mirror/eval", digest, tmp_path / "pull"
        ).record_json
        == release.record_json
    )


def test_copy_oci_without_referrers_copies_only_the_artifact(
    release: _Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FakeRegistry("https://source.example")
    mirror = FakeRegistry("https://mirror.example", realm="https://auth.mirror.example")
    serve(monkeypatch, source, mirror)
    digest, _record_ref, _approval_ref = _push_with_referrers(
        release, "https://source.example"
    )

    copy_oci(
        "https://source.example",
        "acme/eval",
        digest,
        "https://mirror.example",
        "mirror/eval",
        "1.2.0",
    )

    assert (
        list_referrers(
            "https://mirror.example", "mirror/eval", digest, RECORD_MEDIA_TYPE
        )
        == []
    )


# ---------------------------------------------------------------------------
# Public services


_PUBLIC_HOSTS = [
    *distribution.PUBLIC_SERVICES,
    "us.gcr.io",
    "europe-docker.pkg.dev.gcr.io",
    "PyPI.org",
]


def _publishers(tmp_path: Path, wheel_path: Path, layout: Path) -> dict:
    digest = "sha256:" + "0" * 64
    return {
        "publish_wheel": lambda url: publish_wheel(wheel_path, url, "u", "p"),
        "push_oci": lambda url: push_oci(layout, url, "acme/eval", "1.2.0"),
        "copy_oci": lambda url: copy_oci(
            "https://registry.example", "acme/eval", digest, url, "acme/eval", "1.2.0"
        ),
        "push_referrer": lambda url: push_referrer(
            url,
            "acme/eval",
            digest,
            APPROVAL_MEDIA_TYPE,
            b"{}",
            APPROVAL_MEDIA_TYPE,
            "AAAA",
        ),
    }


@pytest.mark.parametrize("host", _PUBLIC_HOSTS)
@pytest.mark.parametrize(
    "publisher", ["publish_wheel", "push_oci", "copy_oci", "push_referrer"]
)
def test_publishing_to_a_public_service_is_refused(
    release: _Release,
    wheel: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    publisher: str,
) -> None:
    def no_request(*args: object, **kwargs: object) -> None:
        raise AssertionError("_request must not be called")

    monkeypatch.setattr(distribution, "_request", no_request)
    publish = _publishers(tmp_path, wheel, release.layout())[publisher]

    with pytest.raises(DistributionError) as caught:
        publish(f"https://{host}/")

    assert str(caught.value) == (
        f"refusing to publish to public service {host.lower()}"
    )


def test_similar_private_host_is_not_refused() -> None:
    distribution._refuse_public_target("https://notpypi.org/")
    distribution._refuse_public_target("https://registry.example/ghcr.io")


# ---------------------------------------------------------------------------
# Local demo registry


@pytest.mark.skipif(
    os.environ.get("GB_DEMO_REGISTRIES") != "1",
    reason="set GB_DEMO_REGISTRIES=1 to use the local demo services",
)
def test_demo_registry_referrers_round_trip(tmp_path: Path) -> None:
    release = _Release(tmp_path, version=f"0.{int(time.time())}.0")
    registry = "http://127.0.0.1:5002"
    repository = "test/p4-referrers"
    digest = push_oci(
        release.layout(tree_only=True),
        registry,
        repository,
        release.record.version,
    )
    record_ref = push_referrer(
        registry,
        repository,
        digest,
        RECORD_MEDIA_TYPE,
        release.record_json,
        RECORD_MEDIA_TYPE,
        release.signature,
    )

    found = list_referrers(registry, repository, digest, RECORD_MEDIA_TYPE)
    assert record_ref in [entry["digest"] for entry in found]
    record_json, signature = pull_referrer(registry, repository, record_ref)
    assert release.verify(record_json, signature) == "test-ci"

    copied = copy_oci(
        registry,
        repository,
        digest,
        registry,
        f"{repository}-copy",
        release.record.version,
        referrers=True,
    )
    assert copied == digest
    copied_refs = list_referrers(
        registry, f"{repository}-copy", digest, RECORD_MEDIA_TYPE
    )
    assert record_ref in [entry["digest"] for entry in copied_refs]
    bundle = pull_oci(registry, f"{repository}-copy", digest, tmp_path / "pull")
    verify_tree(bundle.tree, ReleaseRecord.from_json(record_json))
