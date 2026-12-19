#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""``gb catalogue add``/``update`` with PyPI and OCI pins, ``package
--oci-tree-only``, ``push-release-referrer`` and ``approve --oci-*``.

The index is :class:`libgbtest.pypi.PyPIServer` on 127.0.0.1; the registry
is :class:`libgbtest.oci.FakeRegistry` routed in place of
``requests.Session``.
"""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from libgbtest.catalogue import (
    catalogue_name,
    new_keypair,
    publish_release_oci,
    publish_release_pypi,
    release_catalogue,
)
from libgbtest.oci import FakeRegistry, serve
from libgbtest.pypi import PyPIServer

from gbcli.commands.command_catalogue import cli
from gbcommon.catalogue.approval import verify_approval
from gbcommon.catalogue.distribution import (
    APPROVAL_MEDIA_TYPE,
    RECORD_MEDIA_TYPE,
    list_referrers,
    pull_referrer,
)
from gbcommon.catalogue.signing import TrustedSigner
from gbserver.catalogue import parse_catalogue_entries

pytestmark = pytest.mark.standalone

REGISTRY = "https://registry.example"
REPOSITORY = "acme/eval-steps"


def _invoke(args):
    return CliRunner(mix_stderr=False).invoke(cli, [str(a) for a in args])


@pytest.fixture(name="released")
def _released(tmp_path):
    return release_catalogue(tmp_path, key_stem="acme-ci")


@pytest.fixture(name="registry")
def _registry(monkeypatch):
    registry = FakeRegistry(REGISTRY)
    serve(monkeypatch, registry)
    return registry


def _space(tmp_path: Path) -> Path:
    path = tmp_path / "space.yaml"
    path.write_text("name: test\n", encoding="utf-8")
    return path


def _entries(space: Path) -> list:
    return yaml.safe_load(space.read_text())["catalogues"]


def test_add_pypi_pin_writes_digest(tmp_path, released):
    wheels = tmp_path / "wheels"
    _wheel, digest = publish_release_pypi(released, wheels)
    space = _space(tmp_path)
    package = f"gb-catalogue-{catalogue_name(released)}"
    with PyPIServer(wheels) as index:
        uri = f"pypi+{index.simple_url}/{package}"
        result = _invoke(
            [
                "add",
                space,
                "acme",
                "--uri",
                uri,
                "--version",
                released.version,
                "--trust",
                f"acme-ci={released.public_key}",
            ]
        )
    assert result.exit_code == 0, result.stderr
    assert "signed by acme-ci" in result.stdout
    (entry,) = _entries(space)
    assert entry == {
        "name": "acme",
        "uri": f"{uri}=={released.version}",
        "version": released.version,
        "commit": released.commit,
        "digest": digest,
        "catalogue": catalogue_name(released),
        "source": released.source,
    }
    parse_catalogue_entries(_entries(space))


def test_add_pypi_pin_needs_a_version(tmp_path, released):
    result = _invoke(
        [
            "add",
            _space(tmp_path),
            "acme",
            "--uri",
            "pypi+http://127.0.0.1:1/simple/gb-catalogue-x",
        ]
    )
    assert result.exit_code == 1
    assert "needs --version" in result.stderr


def test_add_pypi_pin_with_a_wrong_trust_fails(tmp_path, released):
    wheels = tmp_path / "wheels"
    publish_release_pypi(released, wheels)
    mallory = new_keypair(tmp_path, "mallory")
    package = f"gb-catalogue-{catalogue_name(released)}"
    with PyPIServer(wheels) as index:
        result = _invoke(
            [
                "add",
                _space(tmp_path),
                "acme",
                "--uri",
                f"pypi+{index.simple_url}/{package}=={released.version}",
                "--trust",
                f"mallory={mallory[1]}",
            ]
        )
    assert result.exit_code == 1
    assert "no trusted signer" in result.stderr


def test_add_git_pin_still_needs_records(tmp_path, released):
    result = _invoke(["add", _space(tmp_path), "acme", "--uri", released.uri])
    assert result.exit_code == 1
    assert "--records is required unless --branch is given" in result.stderr


def test_add_and_update_oci_pin(tmp_path, registry):
    first = release_catalogue(tmp_path, key_stem="acme-ci")
    second = release_catalogue(
        tmp_path,
        version="1.1.0",
        key=(first.private_key, first.public_key),
        record_source=first.source,
    )
    digest1 = publish_release_oci(first, REGISTRY, REPOSITORY, tmp_path)
    digest2 = publish_release_oci(
        second, REGISTRY, REPOSITORY, tmp_path, tree_only=True
    )
    space = _space(tmp_path)
    trust = f"acme-ci={first.public_key}"
    uri = f"oci://registry.example/{REPOSITORY}@{digest1}"
    result = _invoke(["add", space, "acme", "--uri", uri, "--trust", trust])
    assert result.exit_code == 0, result.stderr
    assert _entries(space) == [
        {
            "name": "acme",
            "uri": uri,
            "version": first.version,
            "commit": first.commit,
            "catalogue": catalogue_name(first),
            "source": first.source,
        }
    ]
    result = _invoke(["update", space, "acme", "--digest", digest2, "--trust", trust])
    assert result.exit_code == 0, result.stderr
    assert f"{first.version} -> {second.version}" in result.stdout
    (entry,) = _entries(space)
    assert entry["uri"] == f"oci://registry.example/{REPOSITORY}@{digest2}"
    assert entry["commit"] == second.commit


def test_add_oci_tag_is_refused(tmp_path, registry):
    result = _invoke(
        [
            "add",
            _space(tmp_path),
            "acme",
            "--uri",
            f"oci://registry.example/{REPOSITORY}:1.0.0",
        ]
    )
    assert result.exit_code == 1
    assert "an oci catalogue must be pinned by digest" in result.stderr


def test_package_tree_only_and_push_release_referrer(tmp_path, released, registry):
    record = tmp_path / "release.json"
    record.write_bytes(released.record_json)
    signature = tmp_path / "release.sig"
    signature.write_text(released.signature)
    out = tmp_path / "out"
    result = _invoke(
        [
            "package",
            released.pristine,
            "--record",
            record,
            "--signature",
            signature,
            "--out",
            out,
            "--no-wheel",
            "--oci-tree-only",
        ]
    )
    assert result.exit_code == 0, result.stderr
    layout = Path(result.stdout.strip())
    result = _invoke(
        [
            "push-oci",
            layout,
            "--registry",
            REGISTRY,
            "--repository",
            REPOSITORY,
            "--tag",
            released.version,
        ]
    )
    assert result.exit_code == 0, result.stderr
    digest = result.stdout.strip().rsplit("@", 1)[1]
    manifest = json.loads(registry.manifests[(REPOSITORY, digest)])
    assert len(manifest["layers"]) == 1
    result = _invoke(
        [
            "push-release-referrer",
            "--registry",
            REGISTRY,
            "--repository",
            REPOSITORY,
            "--digest",
            digest,
            "--record",
            record,
            "--signature",
            signature,
        ]
    )
    assert result.exit_code == 0, result.stderr
    (descriptor,) = list_referrers(REGISTRY, REPOSITORY, digest, RECORD_MEDIA_TYPE)
    payload, sig = pull_referrer(
        REGISTRY, REPOSITORY, descriptor["digest"], RECORD_MEDIA_TYPE
    )
    assert payload == released.record_json and sig == released.signature


def test_push_release_referrer_refuses_a_public_registry(tmp_path, released):
    record = tmp_path / "release.json"
    record.write_bytes(released.record_json)
    signature = tmp_path / "release.sig"
    signature.write_text(released.signature)
    result = _invoke(
        [
            "push-release-referrer",
            "--registry",
            "https://ghcr.io",
            "--repository",
            REPOSITORY,
            "--digest",
            "sha256:" + "a" * 64,
            "--record",
            record,
            "--signature",
            signature,
        ]
    )
    assert result.exit_code == 1
    assert "refusing to publish to public service ghcr.io" in result.stderr


def test_approve_pushes_an_oci_referrer(tmp_path, released, registry):
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    security = new_keypair(tmp_path, "security")
    record = tmp_path / "release.json"
    record.write_bytes(released.record_json)
    signature = tmp_path / "release.sig"
    signature.write_text(released.signature)
    result = _invoke(
        [
            "approve",
            "--record",
            record,
            "--signature",
            signature,
            "--key",
            security[0],
            "--approver",
            "org-security",
            "--oci-registry",
            REGISTRY,
            "--oci-repository",
            REPOSITORY,
            "--digest",
            digest,
        ]
    )
    assert result.exit_code == 0, result.stderr
    (descriptor,) = list_referrers(REGISTRY, REPOSITORY, digest, APPROVAL_MEDIA_TYPE)
    payload, sig = pull_referrer(
        REGISTRY, REPOSITORY, descriptor["digest"], APPROVAL_MEDIA_TYPE
    )
    approver = verify_approval(
        payload,
        sig,
        released.record_json,
        [TrustedSigner("org-security", security[1].read_bytes())],
        released.public_key.read_bytes(),
    )
    assert approver == "org-security"


def test_approve_needs_somewhere_to_write(tmp_path, released):
    result = _invoke(
        [
            "approve",
            "--record",
            tmp_path / "r.json",
            "--signature",
            tmp_path / "r.sig",
            "--key",
            tmp_path / "k",
            "--approver",
            "x",
        ]
    )
    assert result.exit_code == 1
    assert "nowhere to write the approval" in result.stderr
