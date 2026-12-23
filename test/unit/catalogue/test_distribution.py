#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for :mod:`gbcommon.catalogue.distribution`.

Step trees and channel repositories are plain directories; registries are
in-process fakes (:mod:`libgbtest.oci`), the simple index a loopback HTTP
server (:mod:`libgbtest.pypi`).  Nothing here reaches the network.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import stat
import tarfile
import zipfile
from pathlib import Path, PurePosixPath

import pytest
import yaml
from libgbtest.oci import FakeRegistry
from libgbtest.oci import FakeResponse as _Response
from libgbtest.oci import serve
from libgbtest.pypi import PyPIServer

import gbcommon.catalogue.distribution as distribution
from gbcommon.catalogue.channel import (
    load_channel_index,
    sign_channel_index,
    verify_channel_index,
)
from gbcommon.catalogue.distribution import (
    CHANNEL_ARTIFACT_TYPE,
    CHANNEL_CONFIG_MEDIA_TYPE,
    CHANNEL_TREE_MEDIA_TYPE,
    MANIFEST_MEDIA_TYPE,
    STEP_ARTIFACT_TYPE,
    STEP_CONFIG_MEDIA_TYPE,
    STEP_RECORD_MEDIA_TYPE,
    STEP_SIGNATURE_MEDIA_TYPE,
    STEP_TREE_MEDIA_TYPE,
    DistributionError,
    build_channel_oci_layout,
    build_channel_wheel,
    build_step_oci_layout,
    build_step_wheel,
    fetch_latest_wheel,
    fetch_wheel,
    publish_wheel,
    pull_channel_oci,
    pull_step_oci,
    push_oci,
    unpack_channel_wheel,
    unpack_step_wheel,
)
from gbcommon.catalogue.signing import generate_keypair, sign_blob
from gbcommon.catalogue.steprelease import (
    StepReleaseRecord,
    build_step_release_record,
    verify_step_release,
)

pytestmark = pytest.mark.standalone

_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_SOURCE = "https://git.example.com/acme/eval-steps"
_CHANNEL = "acme"


# ---------------------------------------------------------------------------
# Helpers


def _write(path: Path, content: bytes | str, mode: int | None = None) -> Path:
    """Write ``content`` to ``path``, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    if mode is not None:
        path.chmod(mode)
    return path


def _step_repo(tmp_path: Path) -> Path:
    """A step repository whose working tree holds one released step.

    The step declares a shared file at the repository root, so a packaged
    archive must carry it at its repository-relative path for the content
    hash to verify after unpacking.
    """
    repo = tmp_path / "repo"
    _write(
        repo / "eval/toy/definition.yaml",
        yaml.safe_dump(
            {
                "name": "eval/toy",
                "major": 1,
                "version": "1.2.0",
                "description": "A test step.",
                "config": {"type": "object"},
                "shared_files": ["common/lib.sh"],
            },
            sort_keys=False,
        ),
    )
    _write(repo / "eval/toy/main.py", "print('hello')\n")
    _write(repo / "eval/toy/run.sh", "#!/bin/sh\necho hello\n", 0o755)
    _write(repo / "common/lib.sh", "echo shared\n")
    # Never packaged, whatever the archive.
    _write(repo / ".git/config", "gitdir: elsewhere\n")
    _write(repo / "__pycache__/junk.pyc", b"junk")
    _write(repo / ".DS_Store", b"junk")
    return repo


def _release(
    repo: Path, tmp_path: Path
) -> "tuple[StepReleaseRecord, bytes, str, bytes]":
    """Build and sign the step release record of the repo's working tree.

    The record's version is the definition's, so a caller that rewrites the
    definition first releases the new version.
    """
    private_path = tmp_path / "keys" / "private.pem"
    public_path = tmp_path / "keys" / "public.pem"
    generate_keypair(private_path, public_path)
    record = build_step_release_record(repo, "eval/toy", _COMMIT, source=_SOURCE)
    record_json = record.to_canonical_json()
    signature = sign_blob(record_json, private_path.read_bytes())
    return record, record_json, signature, public_path.read_bytes()


def _channel_repo(tmp_path: Path) -> Path:
    """A channel repository: a signed channel.yaml and the keys it carries."""
    root = tmp_path / "channel"
    private, public = tmp_path / "chan.key", tmp_path / "chan.pub"
    generate_keypair(private, public)
    _write(
        root / "channel.yaml",
        yaml.safe_dump(
            {
                "channel": _CHANNEL,
                "repositories": [
                    {
                        "uri": "https://git.example.com/acme/eval-steps.git",
                        "signer": "ab" * 32,
                        "steps": {"eval/toy": {"versions": ["1.2.0"]}},
                    }
                ],
            },
            sort_keys=False,
        ),
    )
    (root / "channel.yaml.sig").write_text(
        sign_channel_index(load_channel_index(root), private.read_bytes()) + "\n",
        encoding="ascii",
    )
    (root / "keys").mkdir(parents=True, exist_ok=True)
    (root / "keys" / ("ab" * 32 + ".pem")).write_bytes(b"a public key\n")
    # Never packaged: git metadata and the maintainer's private key.
    _write(root / ".git/config", "gitdir: elsewhere\n")
    _write(root / ".keys/acme.pem", b"private key material\n")
    return root


def _verify_bundle(bundle, public_pem: bytes) -> StepReleaseRecord:
    """Verify a bundle's signature and tree, returning the parsed record."""
    return verify_step_release(
        bundle.record_json, bundle.signature, public_pem, bundle.tree
    )


def _zip_member(
    archive: zipfile.ZipFile,
    name: str,
    data: bytes,
    mode: int,
) -> None:
    """Add one member with a Unix mode to a zip archive."""
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = mode << 16
    archive.writestr(info, data)


def _layout_manifest(layout: Path) -> dict:
    """The parsed manifest of an OCI layout."""
    index = json.loads((layout / "index.json").read_text())
    descriptor = index["manifests"][0]
    return json.loads(
        (layout / "blobs" / "sha256" / descriptor["digest"][7:]).read_bytes()
    )


# ---------------------------------------------------------------------------
# Step wheel


def test_step_wheel_is_byte_identical(tmp_path: Path) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)

    first = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "a")
    second = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "b")

    assert first.name == "acme_eval_toy-1.2.0-py3-none-any.whl"
    assert first.name == second.name
    assert first.read_bytes() == second.read_bytes()

    with zipfile.ZipFile(first) as archive:
        names = archive.namelist()
        assert names == sorted(names)
        assert all(
            info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist()
        )
        assert not any(".git" in name for name in names)
        assert not any("__pycache__" in name for name in names)
        assert not any(".DS_Store" in name for name in names)
        # The shared file rides at its repository-relative path.
        assert "gb_step_acme_eval_toy/tree/common/lib.sh" in names
        assert "gb_step_acme_eval_toy/tree/eval/toy/run.sh" in names
        assert (
            stat.S_IMODE(
                archive.getinfo(
                    "gb_step_acme_eval_toy/tree/eval/toy/run.sh"
                ).external_attr
                >> 16
            )
            == 0o755
        )
        assert (
            stat.S_IMODE(
                archive.getinfo(
                    "gb_step_acme_eval_toy/tree/eval/toy/main.py"
                ).external_attr
                >> 16
            )
            == 0o644
        )
        assert archive.read("gb_step_acme_eval_toy/release.json") == record_json
        assert archive.read("gb_step_acme_eval_toy/release.sig").decode() == signature


def test_step_wheel_metadata_and_record(tmp_path: Path) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    wheel = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "dist")

    with zipfile.ZipFile(wheel) as archive:
        metadata = archive.read(
            "gb_step_acme_eval_toy-1.2.0.dist-info/METADATA"
        ).decode()
        assert "Metadata-Version: 2.1" in metadata
        assert "Name: acme-eval-toy" in metadata
        assert "Version: 1.2.0" in metadata
        assert "Summary: Granite.build step release acme/eval/toy 1.2.0" in metadata
        wheel_info = archive.read("gb_step_acme_eval_toy-1.2.0.dist-info/WHEEL")
        wheel_info.decode()
        assert b"Tag: py3-none-any" in wheel_info

        record_text = archive.read(
            "gb_step_acme_eval_toy-1.2.0.dist-info/RECORD"
        ).decode()
        rows = {row[0]: row for row in csv.reader(io.StringIO(record_text))}
        for name in archive.namelist():
            data = archive.read(name)
            if name.endswith("/RECORD"):
                assert rows[name][1:] == ["", ""]
                continue
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            assert rows[name][1] == f"sha256={digest}"
            assert rows[name][2] == str(len(data))


def test_step_wheel_unpack_round_trip(tmp_path: Path) -> None:
    repo = _step_repo(tmp_path)
    record, record_json, signature, public_pem = _release(repo, tmp_path)
    wheel = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "dist")

    bundle = unpack_step_wheel(wheel, tmp_path / "unpacked")

    assert bundle.record_json == record_json
    assert bundle.signature == signature
    assert bundle.tree == tmp_path / "unpacked" / "gb_step_acme_eval_toy" / "tree"
    assert (bundle.tree / "eval/toy/main.py").read_text() == "print('hello')\n"
    assert os.access(bundle.tree / "eval/toy/run.sh", os.X_OK)
    # The unpacked tree is a repository root: the shared file sits where the
    # content hash expects it, so the release verifies against it.
    assert _verify_bundle(bundle, public_pem) == record


@pytest.mark.parametrize(
    ("member", "mode"),
    [
        ("../escape", 0o100644),
        ("/absolute", 0o100644),
        ("gb_step_x/tree/../../escape", 0o100644),
        ("..\\windows-escape", 0o100644),
        ("gb_step_x/tree/link", stat.S_IFLNK | 0o777),
        ("gb_step_x/tree/fifo", stat.S_IFIFO | 0o644),
    ],
)
def test_unpack_wheel_rejects_unsafe_members(
    tmp_path: Path, member: str, mode: int
) -> None:
    wheel = tmp_path / "bad.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        _zip_member(archive, member, b"payload", mode)
        _zip_member(archive, "gb_step_x/release.json", b"{}", 0o100644)
        _zip_member(archive, "gb_step_x/release.sig", b"AAAA", 0o100644)
        _zip_member(archive, "gb_step_x/tree/keep", b"keep", 0o100644)

    with pytest.raises(DistributionError) as caught:
        unpack_step_wheel(wheel, tmp_path / "dest")

    assert "archive member" in str(caught.value)
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / "windows-escape").exists()


def test_unpack_wheel_rejects_duplicate_paths(tmp_path: Path) -> None:
    wheel = tmp_path / "duplicate.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        _zip_member(archive, "gb_step_x/tree/file", b"one", 0o100644)
        _zip_member(archive, "gb_step_x/tree/file", b"two", 0o100644)

    with pytest.raises(DistributionError, match="duplicate"):
        unpack_step_wheel(wheel, tmp_path / "dest")


def test_unpack_step_wheel_requires_exactly_one_release(tmp_path: Path) -> None:
    wheel = tmp_path / "two-releases.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        _zip_member(archive, "gb_step_x/release.json", b"{}", 0o100644)
        _zip_member(archive, "gb_step_x/release.sig", b"AAAA", 0o100644)
        _zip_member(archive, "gb_step_y/release.json", b"{}", 0o100644)
        _zip_member(archive, "gb_step_y/release.sig", b"AAAA", 0o100644)
    with pytest.raises(DistributionError, match="exactly one"):
        unpack_step_wheel(wheel, tmp_path / "dest")

    wheel = tmp_path / "no-tree.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        _zip_member(archive, "gb_step_x/release.json", b"{}", 0o100644)
        _zip_member(archive, "gb_step_x/release.sig", b"AAAA", 0o100644)
    with pytest.raises(DistributionError, match="tree directory"):
        unpack_step_wheel(wheel, tmp_path / "dest")


# ---------------------------------------------------------------------------
# Channel wheel


def test_channel_wheel_carries_the_index_tree(tmp_path: Path) -> None:
    root = _channel_repo(tmp_path)
    wheel = build_channel_wheel(root, _CHANNEL, "1.0.0", tmp_path / "dist")

    assert wheel.name == "gb_channel_acme-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert not any(".git" in name for name in names)
        assert not any(".keys" in name for name in names)
        assert "gb_channel_acme/tree/channel.yaml" in names
        assert "gb_channel_acme/tree/channel.yaml.sig" in names
        assert f"gb_channel_acme/tree/keys/{'ab' * 32}.pem" in names

    # A server unpacks the wheel and verifies the index as from git.
    tree = unpack_channel_wheel(wheel, tmp_path / "unpacked")
    index = load_channel_index(tree)
    assert index.channel == _CHANNEL
    signature = (tree / "channel.yaml.sig").read_text(encoding="ascii").strip()
    public_pem = (tmp_path / "chan.pub").read_bytes()
    verify_channel_index(index, signature, public_pem)


def test_channel_wheel_is_byte_identical(tmp_path: Path) -> None:
    root = _channel_repo(tmp_path)
    first = build_channel_wheel(root, _CHANNEL, "1.0.0", tmp_path / "a")
    second = build_channel_wheel(root, _CHANNEL, "1.0.0", tmp_path / "b")
    assert first.read_bytes() == second.read_bytes()


def test_channel_wheel_requires_a_semver_version(tmp_path: Path) -> None:
    root = _channel_repo(tmp_path)
    with pytest.raises(DistributionError, match="MAJOR.MINOR.PATCH"):
        build_channel_wheel(root, _CHANNEL, "latest", tmp_path / "dist")


def test_channel_packaging_excludes_the_offered_state(tmp_path: Path) -> None:
    """An ``offered.json`` at the channel root is never published.

    The offered-versions list is server state a refresh keeps outside the
    fetched index tree and ignores there, so a packaged index (wheel or OCI
    artifact) carries no copy of it either.
    """
    root = _channel_repo(tmp_path)
    (root / "offered.json").write_text('{"eval/toy": ["9.9.9"]}', encoding="utf-8")

    wheel = build_channel_wheel(root, _CHANNEL, "1.0.0", tmp_path / "dist")
    with zipfile.ZipFile(wheel) as archive:
        assert not any(name.endswith("/offered.json") for name in archive.namelist())
    tree = unpack_channel_wheel(wheel, tmp_path / "unpacked")
    assert not (tree / "offered.json").exists()

    layout = build_channel_oci_layout(root, _CHANNEL, "1.0.0", tmp_path / "layout")
    manifest = _layout_manifest(layout)
    tree_digest = manifest["layers"][0]["digest"]
    with tarfile.open(
        fileobj=io.BytesIO(
            (layout / "blobs" / "sha256" / tree_digest[7:]).read_bytes()
        ),
        mode="r:gz",
    ) as archive:
        assert not any(member.name == "offered.json" for member in archive.getmembers())


# ---------------------------------------------------------------------------
# Publishing and fetching wheels


def test_publish_wheel_uses_legacy_upload_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    wheel = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "dist")
    captured: dict[str, object] = {}

    def fake_request(method: str, url: str, **kwargs: object) -> _Response:
        captured["method"] = method
        captured["url"] = url
        captured.update(kwargs)
        return _Response(200)

    monkeypatch.setattr(distribution, "_request", fake_request)
    publish_wheel(wheel, "http://127.0.0.1:8081/", "demo", "demo")

    assert captured["method"] == "POST"
    assert captured["url"] == "http://127.0.0.1:8081/"
    fields = captured["data"]
    assert isinstance(fields, dict)
    assert fields[":action"] == "file_upload"
    assert fields["name"] == "acme-eval-toy"
    assert fields["version"] == "1.2.0"
    assert fields["sha256_digest"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    access = captured["access"]
    assert isinstance(access, distribution.HttpAccess)
    assert (access.username, access.password) == ("demo", "demo")
    assert captured["preemptive_basic"] is True
    files = captured["files"]
    assert isinstance(files, dict)
    assert files["content"][0] == wheel.name


def test_fetch_wheel_from_a_simple_index(tmp_path: Path) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    wheel = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "dist")

    with PyPIServer(tmp_path / "dist") as index:
        fetched = fetch_wheel(
            index.simple_url, "acme-eval-toy", "1.2.0", tmp_path / "downloaded"
        )
    assert fetched.name == wheel.name
    assert fetched.read_bytes() == wheel.read_bytes()


def test_fetch_latest_wheel_picks_the_highest_version(tmp_path: Path) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    first = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "v1")
    # A second index version: re-release at 2.0.0 (definition updated too).
    _write(
        repo / "eval/toy/definition.yaml",
        yaml.safe_dump(
            {
                "name": "eval/toy",
                "major": 2,
                "version": "2.0.0",
                "description": "A test step.",
                "config": {"type": "object"},
                "shared_files": ["common/lib.sh"],
            },
            sort_keys=False,
        ),
    )
    _record2, record_json2, signature2, _public2 = _release(repo, tmp_path)
    second = build_step_wheel(repo, record_json2, signature2, _CHANNEL, tmp_path / "v2")

    served = tmp_path / "served"
    served.mkdir()
    served.joinpath(first.name).write_bytes(first.read_bytes())
    served.joinpath(second.name).write_bytes(second.read_bytes())
    with PyPIServer(served) as index:
        fetched = fetch_latest_wheel(index.simple_url, "acme-eval-toy", tmp_path / "d")
    assert fetched.name == second.name


def test_fetch_wheel_rejects_a_hash_mismatch(tmp_path: Path) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    wheel = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "dist")

    with PyPIServer(
        tmp_path / "dist",
        fragments={wheel.name: "00" * 32},
    ) as index:
        with pytest.raises(DistributionError, match="sha256 mismatch"):
            fetch_wheel(index.simple_url, "acme-eval-toy", "1.2.0", tmp_path / "d")


def test_fetch_wheel_refuses_a_missing_wheel(tmp_path: Path) -> None:
    # The project exists but holds only an unversioned wheel: an exact
    # version fetch finds nothing, and so does a latest-version fetch.
    served = tmp_path / "served"
    served.mkdir()
    (served / "acme_eval_toy-dev1-py3-none-any.whl").write_bytes(b"not a release")
    with PyPIServer(served) as index:
        with pytest.raises(DistributionError, match="no wheel for"):
            fetch_wheel(index.simple_url, "acme-eval-toy", "1.2.0", tmp_path / "d")
        with pytest.raises(DistributionError, match="no versioned wheel"):
            fetch_latest_wheel(index.simple_url, "acme-eval-toy", tmp_path / "d")


def test_fetch_wheel_refuses_an_unknown_project(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    with PyPIServer(empty) as index:
        with pytest.raises(DistributionError, match="HTTP 404"):
            fetch_wheel(index.simple_url, "acme-eval-toy", "1.2.0", tmp_path / "d")


def test_a_simple_page_larger_than_the_cap_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A simple page over :data:`SIMPLE_PAGE_LIMIT` is refused, streamed.

    The page is read before any wheel hash is known, so a hostile or
    compromised index must not be able to exhaust the process with an
    unbounded page: the fetch stops once the body passes the cap, instead
    of buffering whatever the index serves.
    """
    monkeypatch.setattr(distribution, "SIMPLE_PAGE_LIMIT", 64)
    # The project page is 256 bytes of body, over the patched cap.
    with PyPIServer(
        tmp_path / "dist", extra_files={"/simple/acme-eval-toy/": b"x" * 256}
    ) as index:
        with pytest.raises(DistributionError, match="larger than 64"):
            fetch_wheel(index.simple_url, "acme-eval-toy", "1.2.0", tmp_path / "d")
        with pytest.raises(DistributionError, match="larger than 64"):
            fetch_latest_wheel(index.simple_url, "acme-eval-toy", tmp_path / "d")


def test_a_wheel_larger_than_the_cap_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wheel over :data:`WHEEL_LIMIT` is refused before its hash is read.

    The download happens before the fragment or pinned sha256 is checked,
    so an unbounded response would let a hostile index or mirror exhaust
    the process (and the scratch disk) with bytes no hash ever verifies.
    """
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "dist")
    monkeypatch.setattr(distribution, "WHEEL_LIMIT", 64)

    with PyPIServer(tmp_path / "dist") as index:
        with pytest.raises(DistributionError, match="larger than 64"):
            fetch_wheel(index.simple_url, "acme-eval-toy", "1.2.0", tmp_path / "d")


def test_publishing_to_public_services_is_refused(tmp_path: Path) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    wheel = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "dist")
    for url in ("https://upload.pypi.org/legacy/", "https://test.pypi.org/legacy/"):
        with pytest.raises(DistributionError, match="public service"):
            publish_wheel(wheel, url, "demo", "demo")
    layout = build_step_oci_layout(
        repo, record_json, signature, _CHANNEL, tmp_path / "layout"
    )
    for registry in ("https://ghcr.io", "https://quay.io"):
        with pytest.raises(DistributionError, match="public service"):
            push_oci(layout, registry, "acme/eval-toy", "1.2.0")


# ---------------------------------------------------------------------------
# OCI artifacts


def test_step_oci_layout_is_deterministic(tmp_path: Path) -> None:
    repo = _step_repo(tmp_path)
    record, record_json, signature, _public = _release(repo, tmp_path)

    first = build_step_oci_layout(
        repo, record_json, signature, _CHANNEL, tmp_path / "first"
    )
    second = build_step_oci_layout(
        repo, record_json, signature, _CHANNEL, tmp_path / "second"
    )

    assert (first / "oci-layout").exists()
    assert (first / "index.json").read_bytes() == (second / "index.json").read_bytes()
    manifest = _layout_manifest(first)
    assert manifest["mediaType"] == MANIFEST_MEDIA_TYPE
    assert manifest["artifactType"] == STEP_ARTIFACT_TYPE
    assert manifest["config"]["mediaType"] == STEP_CONFIG_MEDIA_TYPE
    assert [layer["mediaType"] for layer in manifest["layers"]] == [
        STEP_TREE_MEDIA_TYPE,
        STEP_RECORD_MEDIA_TYPE,
        STEP_SIGNATURE_MEDIA_TYPE,
    ]
    config = json.loads(
        (first / "blobs" / "sha256" / manifest["config"]["digest"][7:]).read_bytes()
    )
    assert config == {
        "channel": _CHANNEL,
        "step": "eval/toy",
        "version": "1.2.0",
        "commit": _COMMIT,
    }
    assert (
        first / "blobs" / "sha256" / manifest["layers"][1]["digest"][7:]
    ).read_bytes() == record_json
    assert (
        first / "blobs" / "sha256" / manifest["layers"][2]["digest"][7:]
    ).read_text() == signature
    # The tree layer carries the step dir and the shared file, at their
    # repository-relative paths, as a deterministic tar.
    tree_bytes = (
        first / "blobs" / "sha256" / manifest["layers"][0]["digest"][7:]
    ).read_bytes()
    with tarfile.open(fileobj=io.BytesIO(tree_bytes), mode="r:gz") as archive:
        names = [member.name for member in archive.getmembers()]
        assert names == sorted(names)
        assert "eval/toy/main.py" in names
        assert "common/lib.sh" in names
        assert not any(".git" in name for name in names)
        for member in archive.getmembers():
            assert member.mtime == 0


def test_step_oci_push_pull_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _step_repo(tmp_path)
    record, record_json, signature, public_pem = _release(repo, tmp_path)
    layout = build_step_oci_layout(
        repo, record_json, signature, _CHANNEL, tmp_path / "layout"
    )
    registry = FakeRegistry()
    serve(monkeypatch, registry)

    digest = push_oci(layout, "https://registry.example", "acme/eval-toy", "1.2.0")
    assert digest.startswith("sha256:")

    bundle = pull_step_oci(
        "https://registry.example", "acme/eval-toy", "1.2.0", tmp_path / "pull"
    )
    assert _verify_bundle(bundle, public_pem) == record

    # A digest reference serves the same artifact.
    by_digest = pull_step_oci(
        "https://registry.example", "acme/eval-toy", digest, tmp_path / "pull2"
    )
    assert by_digest.record_json == bundle.record_json


def test_channel_oci_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _channel_repo(tmp_path)
    layout = build_channel_oci_layout(root, _CHANNEL, "1.0.0", tmp_path / "layout")
    manifest = _layout_manifest(layout)
    assert manifest["artifactType"] == CHANNEL_ARTIFACT_TYPE
    assert manifest["config"]["mediaType"] == CHANNEL_CONFIG_MEDIA_TYPE
    assert [layer["mediaType"] for layer in manifest["layers"]] == [
        CHANNEL_TREE_MEDIA_TYPE
    ]

    registry = FakeRegistry()
    serve(monkeypatch, registry)
    digest = push_oci(layout, "https://registry.example", "acme/channel", "index")
    assert digest.startswith("sha256:")

    tree, pulled_digest = pull_channel_oci(
        "https://registry.example", "acme/channel", "index", tmp_path / "pull"
    )
    assert pulled_digest == digest
    index = load_channel_index(tree)
    assert index.channel == _CHANNEL
    signature = (tree / "channel.yaml.sig").read_text(encoding="ascii").strip()
    verify_channel_index(index, signature, (tmp_path / "chan.pub").read_bytes())
    # The private key never travelled.
    assert not (tree / ".keys").exists()


def test_pull_step_oci_rejects_a_tampered_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    layout = build_step_oci_layout(
        repo, record_json, signature, _CHANNEL, tmp_path / "layout"
    )
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    push_oci(layout, "https://registry.example", "acme/eval-toy", "1.2.0")
    # Tamper with the tree blob the registry serves.
    manifest = _layout_manifest(layout)
    tree_digest = manifest["layers"][0]["digest"]
    registry.blobs[tree_digest] = b"tampered bytes"

    with pytest.raises(
        DistributionError,
        match=r"blob sha256:[0-9a-f]+: (size mismatch|content does not match)",
    ):
        pull_step_oci(
            "https://registry.example", "acme/eval-toy", "1.2.0", tmp_path / "pull"
        )


def test_pull_step_oci_rejects_a_wrong_layer_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    layout = build_step_oci_layout(
        repo, record_json, signature, _CHANNEL, tmp_path / "layout"
    )
    manifest = _layout_manifest(layout)
    # Drop the signature layer from the manifest the registry serves.
    del manifest["layers"][2]
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    registry.blobs["sha256:" + hashlib.sha256(manifest_bytes.encode()).hexdigest()] = (
        manifest_bytes.encode()
    )
    registry.manifests[("acme/eval-toy", "1.2.0")] = manifest_bytes.encode()

    with pytest.raises(DistributionError, match="must have 3 layers"):
        pull_step_oci(
            "https://registry.example", "acme/eval-toy", "1.2.0", tmp_path / "pull"
        )


def test_a_blob_larger_than_the_cap_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OCI blob over :data:`BLOB_LIMIT` is refused while streaming.

    Blobs are read before the record signature or the tree content hash
    is checked, so a registry that streams an arbitrarily large body must
    be refused by the absolute cap, not buffered until the process dies.
    """
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    layout = build_step_oci_layout(
        repo, record_json, signature, _CHANNEL, tmp_path / "layout"
    )
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    push_oci(layout, "https://registry.example", "acme/eval-toy", "1.2.0")
    # Every blob of the artifact (the config included) is larger than the
    # patched cap, so the first fetch refuses.
    monkeypatch.setattr(distribution, "BLOB_LIMIT", 64)

    with pytest.raises(DistributionError, match="larger than 64"):
        pull_step_oci(
            "https://registry.example", "acme/eval-toy", "1.2.0", tmp_path / "pull"
        )


def test_a_blob_size_the_registry_declares_cannot_bound_the_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blob fetch is capped at the lesser of its size and the limit.

    The manifest's descriptor size is the registry's own claim: a registry
    that declares a huge layer and streams data must hit the absolute cap,
    not be believed until the process dies buffering the layer.
    """
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    layout = build_step_oci_layout(
        repo, record_json, signature, _CHANNEL, tmp_path / "layout"
    )
    registry = FakeRegistry()
    serve(monkeypatch, registry)
    push_oci(layout, "https://registry.example", "acme/eval-toy", "1.2.0")
    # The served manifest declares the tree layer at 1 GiB while the
    # registry streams 4 KiB for it: over the patched cap either way, but
    # only the cap (not the declared size) may bound the read.
    manifest = _layout_manifest(layout)
    tree_digest = manifest["layers"][0]["digest"]
    registry.blobs[tree_digest] = b"x" * 4096
    manifest["layers"][0]["size"] = 1024**3
    manifest_bytes = json.dumps(
        manifest, sort_keys=True, separators=(",", ":")
    ).encode()
    registry.blobs["sha256:" + hashlib.sha256(manifest_bytes).hexdigest()] = (
        manifest_bytes
    )
    registry.manifests[("acme/eval-toy", "1.2.0")] = manifest_bytes
    monkeypatch.setattr(distribution, "BLOB_LIMIT", 1024)

    # "larger than 1024" (the cap refusing mid-stream), not "size
    # mismatch" (the whole body having been buffered first).
    with pytest.raises(DistributionError, match="larger than 1024"):
        pull_step_oci(
            "https://registry.example", "acme/eval-toy", "1.2.0", tmp_path / "pull"
        )


def _tar_member(
    archive: tarfile.TarFile, name: str, kind: str, data: bytes = b""
) -> None:
    """Add one member of ``kind`` to a tar archive.

    ``kind`` is one of ``file``, ``dir``, ``symlink``, ``hardlink``,
    ``device`` or ``fifo``; a symlink points outside, a hardlink at
    another member, a device at ``/dev/null``'s numbers.
    """
    info = tarfile.TarInfo(name)
    info.mode = 0o644
    if kind == "file":
        archive.addfile(info, io.BytesIO(data))
    elif kind == "dir":
        info.type = tarfile.DIRTYPE
        archive.addfile(info)
    elif kind == "symlink":
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        archive.addfile(info)
    elif kind == "hardlink":
        info.type = tarfile.LNKTYPE
        info.linkname = "target/file"
        archive.addfile(info)
    elif kind == "device":
        info.type = tarfile.CHRTYPE
        info.devmajor = 1
        info.devminor = 3
        archive.addfile(info)
    elif kind == "fifo":
        info.type = tarfile.FIFOTYPE
        archive.addfile(info)
    else:  # pragma: no cover - the tests name the kinds above only
        raise AssertionError(f"unknown member kind {kind!r}")


def _tree_tar(members: list) -> bytes:
    """A gzipped tar layer holding ``[(name, kind, data?)]`` members."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for member in members:
            _tar_member(archive, *member)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("members", "message"),
    [
        ([("link", "symlink")], "symbolic links"),
        ([("hard", "hardlink")], "hard links"),
        ([("dev", "device")], "device files"),
        ([("fifo", "fifo")], "device files"),
        ([("dup", "file", b"one"), ("dup", "file", b"two")], "duplicate path"),
        # A file where a parent directory is needed: the write phase
        # cannot create it, and the unpack is refused (the outer handler
        # reports the file that stands in the way).
        (
            [("parent", "file", b"one"), ("parent/child", "file", b"two")],
            "cannot unpack tree layer",
        ),
    ],
)
def test_extract_tree_tar_rejects_unsafe_members(
    tmp_path: Path, members: list, message: str
) -> None:
    """The tar layer unpack refuses every unsafe member kind.

    The tar path is the one fed by remote OCI registries and mirrors —
    arguably the riskiest unpack in the system — and the wheel tests do
    not reach its own checks: the symlink/hardlink/device/special-file
    rejection, the tar duplicate-path check, and a file standing where a
    parent directory is needed. All members are validated before the
    first byte is written, so a refused layer leaves nothing behind.
    """
    dest = tmp_path / "dest"
    with pytest.raises(DistributionError, match=message):
        distribution._extract_tree_tar(_tree_tar(members), dest)
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / "windows-escape").exists()


def test_safe_target_refuses_a_path_through_a_symlink(tmp_path: Path) -> None:
    """A member whose path crosses a symlink stays inside the destination.

    ``_validate_member_name`` refuses ``..`` long before containment
    matters, so the containment branch of ``_safe_target`` is reached
    only through a symlink planted inside the destination: the resolved
    target must still be within it, or the member is refused.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "link").symlink_to(outside)

    with pytest.raises(DistributionError, match="extracts outside"):
        distribution._safe_target(dest, PurePosixPath("link/file"), "link/file")
    # Nothing was written through the symlink.
    assert list(outside.iterdir()) == []


def test_pull_refuses_plain_http_off_localhost(tmp_path: Path) -> None:
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    layout = build_step_oci_layout(
        repo, record_json, signature, _CHANNEL, tmp_path / "layout"
    )
    with pytest.raises(DistributionError, match="plain HTTP"):
        push_oci(layout, "http://registry.example", "acme/eval-toy", "1.2.0")
    with pytest.raises(DistributionError, match="plain HTTP"):
        pull_step_oci(
            "http://registry.example", "acme/eval-toy", "1.2.0", tmp_path / "pull"
        )


# ---------------------------------------------------------------------------
# Fixes from the channels review


def test_unpack_wheel_refuses_a_name_the_hash_skips(tmp_path: Path) -> None:
    """A wheel cannot carry a ``__pycache__`` or ``*.pyc`` the hash skips."""
    repo = _step_repo(tmp_path)
    _record, record_json, signature, _public = _release(repo, tmp_path)
    wheel = build_step_wheel(repo, record_json, signature, _CHANNEL, tmp_path / "dist")
    with zipfile.ZipFile(wheel, "a") as archive:
        _zip_member(
            archive,
            "gb_step_acme_eval_toy/tree/eval/toy/__pycache__/helper.pyc",
            b"\x00bytecode",
            0o100644,
        )
    with pytest.raises(DistributionError, match="content hash skips"):
        unpack_step_wheel(wheel, tmp_path / "dest")


def test_extract_tree_tar_refuses_a_name_the_hash_skips(tmp_path: Path) -> None:
    """An OCI tree layer cannot carry a name the content hash skips."""
    data = _tree_tar([("eval/toy/__pycache__/helper.pyc", "file", b"\x00bytecode")])
    with pytest.raises(DistributionError, match="content hash skips"):
        distribution._extract_tree_tar(data, tmp_path / "dest")


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "127.0.0.2", "0.0.0.0", "[::1]", "[::ffff:127.0.0.1]", "localhost."],
)
def test_a_remote_index_cannot_link_to_a_loopback_host(
    tmp_path: Path, host: str
) -> None:
    """A download link is followed only when the configured base is loopback."""
    with pytest.raises(DistributionError, match="loopback"):
        distribution._download_wheel(
            "https://index.example/simple/acme-eval-toy/",
            f"https://{host}:9/acme_eval_toy-1.2.0-py3-none-any.whl",
            tmp_path / "download",
            "",
            distribution.HttpAccess(),
        )


def test_an_error_does_not_echo_the_response_body(tmp_path: Path) -> None:
    """An HTTP error names the status only, never the remote body."""
    empty = tmp_path / "empty"
    empty.mkdir()
    with PyPIServer(empty) as index:
        with pytest.raises(DistributionError) as caught:
            fetch_wheel(index.simple_url, "acme-eval-toy", "1.2.0", tmp_path / "d")
    assert "HTTP 404" in str(caught.value)
    assert "not found" not in str(caught.value)


def test_validate_url_refuses_the_delete_character() -> None:
    """The DEL character is a control character the URL policy refuses."""
    with pytest.raises(DistributionError, match="control"):
        distribution._validate_url("https://h/\x7fx")


def test_channel_package_carries_only_the_channel_files(tmp_path: Path) -> None:
    """A channel wheel carries the index, its signature, public keys and docs."""
    root = _channel_repo(tmp_path)
    (root / "signing.key").write_text("private key material\n", encoding="utf-8")
    (root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (root / "README.md").write_text("readme\n", encoding="utf-8")
    (root / "LICENSE").write_text("license\n", encoding="utf-8")

    wheel = build_channel_wheel(root, _CHANNEL, "1.0.0", tmp_path / "dist")
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
    tree = "gb_channel_acme/tree/"
    assert f"{tree}channel.yaml" in names
    assert f"{tree}channel.yaml.sig" in names
    assert f"{tree}keys/{'ab' * 32}.pem" in names
    assert f"{tree}README.md" in names
    assert f"{tree}LICENSE" in names
    assert f"{tree}signing.key" not in names
    assert f"{tree}.env" not in names


def test_channel_package_refuses_a_private_key_in_keys(tmp_path: Path) -> None:
    """A PEM under ``keys/`` that holds a private key is refused."""
    root = _channel_repo(tmp_path)
    (root / "keys" / "acme.pem").write_bytes((tmp_path / "chan.key").read_bytes())
    with pytest.raises(DistributionError, match="private key"):
        build_channel_wheel(root, _CHANNEL, "1.0.0", tmp_path / "dist")
