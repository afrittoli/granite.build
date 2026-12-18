#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for :mod:`gbcommon.catalogue.distribution`."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import tarfile
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import yaml

import gbcommon.catalogue.distribution as distribution
from gbcommon.catalogue.distribution import (
    CONFIG_MEDIA_TYPE,
    MANIFEST_MEDIA_TYPE,
    RECORD_MEDIA_TYPE,
    SIGNATURE_MEDIA_TYPE,
    TREE_MEDIA_TYPE,
    DistributionError,
    ReleaseBundle,
    build_oci_layout,
    build_wheel,
    copy_oci,
    fetch_wheel,
    publish_wheel,
    pull_oci,
    push_oci,
    unpack_wheel,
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
_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEMO_CATALOGUE = _REPO_ROOT / "demo" / "catalogue" / "repos" / "acme-eval-steps"


# ---------------------------------------------------------------------------
# Helpers


def _write(path: Path, content: bytes | str) -> Path:
    """Write ``content`` to ``path``, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    return path


def _definition(name: str, major: int = 1) -> str:
    """Render a minimal valid definition.yaml."""
    return yaml.safe_dump(
        {
            "name": name,
            "major": major,
            "description": "A test step.",
            "config": {"type": "object"},
        },
        sort_keys=False,
    )


def _catalogue(
    root: Path,
    name: str = "acme-eval",
    version: str = "1.2.0",
) -> Path:
    """Create a small catalogue tree with one step."""
    root.mkdir(parents=True, exist_ok=True)
    _write(
        root / "catalogue.yaml",
        yaml.safe_dump({"name": name, "version": version}, sort_keys=False),
    )
    _write(root / "README.md", "# Test catalogue\n")
    step = root / "eval" / "toy"
    _write(step / "definition.yaml", _definition("eval/toy"))
    _write(step / "main.py", "print('hello')\n")
    script = _write(step / "run.sh", "#!/bin/sh\necho hello\n")
    script.chmod(0o755)
    return root


def _release(root: Path, key_dir: Path) -> tuple[ReleaseRecord, bytes, str, bytes]:
    """Build and sign the release record for ``root``."""
    private_path = key_dir / "private.pem"
    public_path = key_dir / "public.pem"
    generate_keypair(private_path, public_path)
    record = build_release_record(root, _COMMIT)
    record_json = record.to_canonical_json()
    signature = sign_blob(record_json, private_path.read_bytes())
    return record, record_json, signature, public_path.read_bytes()


def _verify_bundle(bundle: ReleaseBundle, public_pem: bytes) -> ReleaseRecord:
    """Verify a bundle's signature and tree, returning the parsed record."""
    signer = TrustedSigner("test-ci", public_pem)
    assert verify_release(bundle.record_json, bundle.signature, [signer]) == "test-ci"
    record = ReleaseRecord.from_json(bundle.record_json)
    verify_tree(bundle.tree, record)
    return record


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


def _tree_tar_gz(members: list[tuple[tarfile.TarInfo, bytes]]) -> bytes:
    """Build a tar.gz layer from ``(TarInfo, content)`` pairs."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for info, data in members:
            if info.isreg():
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            else:
                archive.addfile(info)
    return raw.getvalue()


def _regular(name: str, data: bytes = b"x") -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.type = tarfile.REGTYPE
    info.mode = 0o644
    return info, data


class _Response:
    """The slice of ``requests.Response`` used by the distribution module."""

    def __init__(
        self,
        status_code: int,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", "replace")


def _requests_response(
    status_code: int,
    content: bytes = b"",
    headers: dict[str, str] | None = None,
    url: str = "https://registry.example/v2/",
) -> requests.Response:
    """Build a real ``requests.Response`` for a fake transport."""
    response = requests.Response()
    response.status_code = status_code
    response.url = url
    response.headers = requests.structures.CaseInsensitiveDict(headers or {})
    response._content = content
    response._content_consumed = True
    response.raw = io.BytesIO(content)
    return response


class _FakeSession:
    """A context-manager session returning canned responses."""

    def __init__(self, responses: list[_Response]) -> None:
        self.responses = list(responses)
        self.urls: list[str] = []
        self.trust_env = False

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def request(self, method: str, url: str, **kwargs: object) -> _Response:
        self.urls.append(url)
        return self.responses.pop(0)


class _FakeRegistry:
    """A dict-backed OCI registry speaking the distribution API."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.manifests: dict[tuple[str, str], bytes] = {}
        self.uploads: dict[str, bytes] = {}

    def __call__(
        self,
        method: str,
        url: str,
        *,
        allowed: tuple[int, ...] = (200,),
        **kwargs: object,
    ) -> _Response:
        parts = urlsplit(url)
        path = parts.path
        if method == "HEAD":
            match = re.fullmatch(r"/v2/(.+)/blobs/(sha256:[0-9a-f]{64})", path)
            if not match:
                raise DistributionError(f"unexpected HEAD {url}")
            digest = match.group(2)
            return _Response(200 if digest in self.blobs else 404)
        if method == "POST":
            match = re.fullmatch(r"/v2/(.+)/blobs/uploads/", path)
            if not match:
                raise DistributionError(f"unexpected POST {url}")
            return _Response(
                202,
                headers={"Location": f"/v2/{match.group(1)}/blobs/uploads/upload-1"},
            )
        if method == "PUT" and "/blobs/uploads/" in path:
            digest = parse_qs(parts.query).get("digest", [""])[0]
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise DistributionError(f"bad upload digest {digest!r}")
            data = kwargs.get("data", b"")
            assert isinstance(data, bytes)
            self.blobs[digest] = data
            return _Response(201)
        if method == "PUT":
            match = re.fullmatch(r"/v2/(.+)/manifests/([^/]+)", path)
            if not match:
                raise DistributionError(f"unexpected PUT {url}")
            repo, reference = match.group(1), match.group(2)
            data = kwargs.get("data", b"")
            assert isinstance(data, bytes)
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            self.manifests[(repo, reference)] = data
            self.manifests[(repo, digest)] = data
            return _Response(201)
        if method == "GET" and "/blobs/" in path:
            match = re.fullmatch(r"/v2/(.+)/blobs/(sha256:[0-9a-f]{64})", path)
            if not match:
                raise DistributionError(f"unexpected GET {url}")
            digest = match.group(2)
            if digest not in self.blobs:
                raise DistributionError(f"404 for {url}")
            return _Response(200, self.blobs[digest])
        if method == "GET":
            match = re.fullmatch(r"/v2/(.+)/manifests/([^/]+)", path)
            if not match:
                raise DistributionError(f"unexpected GET {url}")
            key = (match.group(1), match.group(2))
            if key not in self.manifests:
                raise DistributionError(f"404 for {url}")
            data = self.manifests[key]
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            return _Response(
                200,
                data,
                headers={
                    "Content-Type": MANIFEST_MEDIA_TYPE,
                    "Docker-Content-Digest": digest,
                },
            )
        raise DistributionError(f"unexpected {method} {url}")


def _manifest_for(registry: _FakeRegistry, repo: str, reference: str) -> dict:
    """Return the parsed manifest stored in a fake registry."""
    return json.loads(registry.manifests[(repo, reference)])


def _add_layer_blobs(registry: _FakeRegistry, manifest: dict) -> None:
    """Store every blob named by ``manifest`` in ``registry``."""
    for descriptor in [manifest["config"], *manifest["layers"]]:
        digest = descriptor["digest"]
        if digest not in registry.blobs:
            raise AssertionError(f"missing test blob {digest}")


def _fake_with_tree(
    tree_layer: bytes,
    record_json: bytes,
    signature: str,
    repo: str = "acme/eval",
    tag: str = "1.2.0",
) -> tuple[_FakeRegistry, str]:
    """Build a fake registry holding a catalogue artifact with ``tree_layer``."""
    registry = _FakeRegistry()
    config = json.dumps(
        {"catalogue": "acme-eval", "version": "1.2.0", "commit": _COMMIT},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    layers = [
        (TREE_MEDIA_TYPE, tree_layer),
        (RECORD_MEDIA_TYPE, record_json),
        (SIGNATURE_MEDIA_TYPE, signature.encode("ascii")),
    ]

    def descriptor(media_type: str, data: bytes) -> dict:
        return {
            "mediaType": media_type,
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }

    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "artifactType": "application/vnd.granite-build.catalogue.v1",
        "config": descriptor(CONFIG_MEDIA_TYPE, config),
        "layers": [descriptor(media_type, data) for media_type, data in layers],
    }
    manifest_bytes = json.dumps(
        manifest, sort_keys=True, separators=(",", ":")
    ).encode()
    registry.blobs[descriptor(CONFIG_MEDIA_TYPE, config)["digest"]] = config
    for _media_type, data in layers:
        registry.blobs[descriptor(_media_type, data)["digest"]] = data
    digest = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
    registry.manifests[(repo, tag)] = manifest_bytes
    registry.manifests[(repo, digest)] = manifest_bytes
    return registry, digest


# ---------------------------------------------------------------------------
# Wheel


def test_build_wheel_is_byte_identical(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "catalogue")
    _write(root / ".git" / "config", "gitdir: elsewhere\n")
    _write(root / "releases" / "old.json", "{}")
    _write(root / "__pycache__" / "junk.pyc", b"junk")
    _write(root / ".DS_Store", b"junk")
    _record, record_json, signature, _public = _release(root, tmp_path / "keys")

    first = build_wheel(root, record_json, signature, tmp_path / "first")
    second = build_wheel(root, record_json, signature, tmp_path / "second")

    assert first.name == "gb_catalogue_acme_eval-1.2.0-py3-none-any.whl"
    assert first.name == second.name
    assert first.read_bytes() == second.read_bytes()

    with zipfile.ZipFile(first) as archive:
        names = archive.namelist()
        assert names == sorted(names)
        assert all(
            info.date_time == (1980, 1, 1, 0, 0, 0) for info in archive.infolist()
        )
        assert not any(".git" in name for name in names)
        assert not any("releases" in name for name in names)
        assert not any("__pycache__" in name for name in names)
        assert not any(".DS_Store" in name for name in names)
        assert "gb_catalogue_acme_eval/tree/eval/toy/run.sh" in names
        assert (
            stat.S_IMODE(
                archive.getinfo(
                    "gb_catalogue_acme_eval/tree/eval/toy/run.sh"
                ).external_attr
                >> 16
            )
            == 0o755
        )
        assert (
            stat.S_IMODE(
                archive.getinfo(
                    "gb_catalogue_acme_eval/tree/eval/toy/main.py"
                ).external_attr
                >> 16
            )
            == 0o644
        )


def test_wheel_metadata_and_record(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "catalogue")
    _record, record_json, signature, _public = _release(root, tmp_path / "keys")
    wheel = build_wheel(root, record_json, signature, tmp_path / "dist")

    with zipfile.ZipFile(wheel) as archive:
        metadata = archive.read(
            "gb_catalogue_acme_eval-1.2.0.dist-info/METADATA"
        ).decode()
        assert "Metadata-Version: 2.1" in metadata
        assert "Name: gb-catalogue-acme-eval" in metadata
        assert "Version: 1.2.0" in metadata
        assert "Summary: Granite.build catalogue release acme-eval 1.2.0" in metadata
        wheel_info = archive.read(
            "gb_catalogue_acme_eval-1.2.0.dist-info/WHEEL"
        ).decode()
        assert "Wheel-Version: 1.0" in wheel_info
        assert "Generator: gb-catalogue" in wheel_info
        assert "Root-Is-Purelib: true" in wheel_info
        assert "Tag: py3-none-any" in wheel_info

        record_text = archive.read(
            "gb_catalogue_acme_eval-1.2.0.dist-info/RECORD"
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


def test_wheel_record_rows_match_every_archived_file(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "catalogue")
    _record, record_json, signature, _public = _release(root, tmp_path / "keys")
    wheel = build_wheel(root, record_json, signature, tmp_path / "dist")

    with zipfile.ZipFile(wheel) as archive:
        record_name = "gb_catalogue_acme_eval-1.2.0.dist-info/RECORD"
        rows = list(csv.reader(io.StringIO(archive.read(record_name).decode())))
        assert all(len(row) == 3 for row in rows)
        by_path = {row[0]: row for row in rows}
        assert set(by_path) == set(archive.namelist())
        for name in archive.namelist():
            data = archive.read(name)
            _path, digest, size = by_path[name]
            if name == record_name:
                assert (digest, size) == ("", "")
                continue
            expected = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            assert digest == f"sha256={expected}"
            assert size == str(len(data))


def test_wheel_unpack_round_trip(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "catalogue")
    record, record_json, signature, public_pem = _release(root, tmp_path / "keys")
    wheel = build_wheel(root, record_json, signature, tmp_path / "dist")

    bundle = unpack_wheel(wheel, tmp_path / "unpacked")

    assert bundle.record_json == record_json
    assert bundle.signature == signature
    assert bundle.tree == tmp_path / "unpacked" / "gb_catalogue_acme_eval" / "tree"
    assert (bundle.tree / "eval" / "toy" / "main.py").read_text() == (
        "print('hello')\n"
    )
    assert os.access(bundle.tree / "eval" / "toy" / "run.sh", os.X_OK)
    assert _verify_bundle(bundle, public_pem) == record


@pytest.mark.parametrize(
    ("member", "mode"),
    [
        ("../escape", 0o100644),
        ("/absolute", 0o100644),
        ("gb_catalogue_x/tree/../../escape", 0o100644),
        ("..\\windows-escape", 0o100644),
        ("gb_catalogue_x/tree/link", stat.S_IFLNK | 0o777),
        ("gb_catalogue_x/tree/fifo", stat.S_IFIFO | 0o644),
    ],
)
def test_unpack_wheel_rejects_unsafe_members(
    tmp_path: Path, member: str, mode: int
) -> None:
    wheel = tmp_path / "bad.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        _zip_member(archive, member, b"payload", mode)
        _zip_member(
            archive,
            "gb_catalogue_x/release.json",
            b"{}",
            0o100644,
        )
        _zip_member(
            archive,
            "gb_catalogue_x/release.sig",
            b"AAAA",
            0o100644,
        )
        _zip_member(
            archive,
            "gb_catalogue_x/tree/keep",
            b"keep",
            0o100644,
        )

    with pytest.raises(DistributionError) as caught:
        unpack_wheel(wheel, tmp_path / "dest")

    assert "archive member" in str(caught.value)
    assert member.replace("\\", "\\\\") in str(caught.value)
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / "windows-escape").exists()


def test_unpack_wheel_rejects_duplicate_paths(tmp_path: Path) -> None:
    wheel = tmp_path / "duplicate.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        _zip_member(archive, "gb_catalogue_x/tree/file", b"one", 0o100644)
        _zip_member(archive, "gb_catalogue_x/tree/file", b"two", 0o100644)

    with pytest.raises(DistributionError, match="duplicate"):
        unpack_wheel(wheel, tmp_path / "dest")


@pytest.mark.parametrize("child", ["pkg/a/b", "pkg/a/b/c"])
def test_unpack_wheel_rejects_member_below_a_file_member(
    tmp_path: Path, child: str
) -> None:
    wheel = tmp_path / "file-parent.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        _zip_member(archive, "pkg/a", b"file", 0o100644)
        _zip_member(archive, child, b"child", 0o100644)

    with pytest.raises(DistributionError) as caught:
        unpack_wheel(wheel, tmp_path / "dest")

    message = str(caught.value)
    assert "pkg/a" in message
    assert child in message
    assert not (tmp_path / "dest").exists()


def test_unpack_wheel_wraps_extraction_os_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _catalogue(tmp_path / "catalogue")
    _record, record_json, signature, _public = _release(root, tmp_path / "keys")
    wheel = build_wheel(root, record_json, signature, tmp_path / "dist")
    real_mkdir = Path.mkdir

    def fail_mkdir(self: Path, *args: object, **kwargs: object) -> None:
        if self.name == "tree":
            raise OSError("read-only file system")
        real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)
    with pytest.raises(DistributionError, match="cannot extract archive member"):
        unpack_wheel(wheel, tmp_path / "dest")


def test_publish_wheel_uses_legacy_upload_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _catalogue(tmp_path / "catalogue")
    _record, record_json, signature, _public = _release(root, tmp_path / "keys")
    wheel = build_wheel(root, record_json, signature, tmp_path / "dist")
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
    assert fields["protocol_version"] == "1"
    assert fields["name"] == "gb-catalogue-acme-eval"
    assert fields["version"] == "1.2.0"
    assert fields["filetype"] == "bdist_wheel"
    assert fields["pyversion"] == "py3"
    assert fields["metadata_version"] == "2.1"
    assert fields["sha256_digest"] == hashlib.sha256(wheel.read_bytes()).hexdigest()
    assert captured["auth"] == ("demo", "demo")
    files = captured["files"]
    assert isinstance(files, dict)
    assert files["content"][0] == wheel.name


def test_fetch_wheel_follows_simple_page_and_checks_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _catalogue(tmp_path / "catalogue")
    _record, record_json, signature, _public = _release(root, tmp_path / "keys")
    wheel = build_wheel(root, record_json, signature, tmp_path / "dist")
    wheel_bytes = wheel.read_bytes()
    digest = hashlib.sha256(wheel_bytes).hexdigest()
    page = '<!html><a href="../../packages/' f'{wheel.name}#sha256={digest}">wheel</a>'
    requested: list[str] = []

    def fake_request(method: str, url: str, **kwargs: object) -> _Response:
        requested.append(url)
        if url.endswith("/simple/gb-catalogue-acme-eval/"):
            return _Response(200, page.encode())
        if url.endswith(f"/{wheel.name}"):
            return _Response(200, wheel_bytes)
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(distribution, "_request", fake_request)
    fetched = fetch_wheel(
        "http://127.0.0.1:8081/simple",
        "gb-catalogue-acme-eval",
        "1.2.0",
        tmp_path / "downloaded",
    )

    assert fetched.name == wheel.name
    assert fetched.read_bytes() == wheel_bytes
    assert requested[0] == ("http://127.0.0.1:8081/simple/gb-catalogue-acme-eval/")


def test_wheel_filename_uses_pep503_normalisation_for_build_and_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _catalogue(tmp_path / "catalogue", name="acme--eval")
    _record, record_json, signature, _public = _release(root, tmp_path / "keys")
    wheel = build_wheel(root, record_json, signature, tmp_path / "dist")
    wheel_bytes = wheel.read_bytes()

    assert wheel.name == "gb_catalogue_acme_eval-1.2.0-py3-none-any.whl"

    page = f'<a href="../../packages/{wheel.name}">wheel</a>'

    def fake_request(method: str, url: str, **kwargs: object) -> _Response:
        if url.endswith("/simple/gb-catalogue-acme-eval/"):
            return _Response(200, page.encode())
        if url.endswith(f"/{wheel.name}"):
            return _Response(200, wheel_bytes)
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(distribution, "_request", fake_request)
    fetched = fetch_wheel(
        "http://127.0.0.1:8081/simple",
        "gb-catalogue-acme--eval",
        "1.2.0",
        tmp_path / "downloaded",
    )

    assert fetched.name == wheel.name
    assert fetched.read_bytes() == wheel_bytes


def test_fetch_wheel_rejects_bad_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = (
        b'<a href="http://127.0.0.1:8081/packages/'
        b"gb_catalogue_acme_eval-1.2.0-py3-none-any.whl"
        b"#sha256=" + b"00" * 32 + b'">wheel</a>'
    )

    def fake_request(method: str, url: str, **kwargs: object) -> _Response:
        if url.endswith("/"):
            return _Response(200, page)
        return _Response(200, b"wheel bytes")

    monkeypatch.setattr(distribution, "_request", fake_request)
    with pytest.raises(DistributionError, match="sha256 mismatch"):
        fetch_wheel(
            "http://127.0.0.1:8081/simple",
            "gb-catalogue-acme-eval",
            "1.2.0",
            tmp_path / "downloaded",
        )


# ---------------------------------------------------------------------------
# OCI layout


def test_oci_layout_is_deterministic_and_describes_release(
    tmp_path: Path,
) -> None:
    root = _catalogue(tmp_path / "catalogue")
    record, record_json, signature, _public = _release(root, tmp_path / "keys")

    first = build_oci_layout(root, record_json, signature, tmp_path / "first")
    second = build_oci_layout(root, record_json, signature, tmp_path / "second")

    assert (first / "oci-layout").exists()
    first_index = json.loads((first / "index.json").read_text())
    second_index = json.loads((second / "index.json").read_text())
    assert first_index == second_index
    descriptor = first_index["manifests"][0]
    manifest_bytes = (
        first / "blobs" / "sha256" / descriptor["digest"][7:]
    ).read_bytes()
    assert (
        manifest_bytes
        == (second / "blobs" / "sha256" / descriptor["digest"][7:]).read_bytes()
    )
    manifest = json.loads(manifest_bytes)
    assert manifest["mediaType"] == MANIFEST_MEDIA_TYPE
    assert manifest["artifactType"] == ("application/vnd.granite-build.catalogue.v1")
    assert manifest["config"]["mediaType"] == CONFIG_MEDIA_TYPE
    assert [layer["mediaType"] for layer in manifest["layers"]] == [
        TREE_MEDIA_TYPE,
        RECORD_MEDIA_TYPE,
        SIGNATURE_MEDIA_TYPE,
    ]
    config = json.loads(
        (first / "blobs" / "sha256" / manifest["config"]["digest"][7:]).read_bytes()
    )
    assert config == {
        "catalogue": record.catalogue,
        "version": record.version,
        "commit": record.commit,
    }
    assert (
        first / "blobs" / "sha256" / manifest["layers"][1]["digest"][7:]
    ).read_bytes() == record_json
    assert (
        first / "blobs" / "sha256" / manifest["layers"][2]["digest"][7:]
    ).read_text() == signature


def test_oci_tree_layer_is_deterministic_tar(
    tmp_path: Path,
) -> None:
    root = _catalogue(tmp_path / "catalogue")
    _record, record_json, signature, _public = _release(root, tmp_path / "keys")
    first = build_oci_layout(root, record_json, signature, tmp_path / "first")
    second = build_oci_layout(root, record_json, signature, tmp_path / "second")
    index = json.loads((first / "index.json").read_text())
    manifest = json.loads(
        (first / "blobs" / "sha256" / index["manifests"][0]["digest"][7:]).read_bytes()
    )
    tree_descriptor = manifest["layers"][0]
    tree_bytes = (
        first / "blobs" / "sha256" / tree_descriptor["digest"][7:]
    ).read_bytes()
    assert (
        tree_bytes
        == (second / "blobs" / "sha256" / tree_descriptor["digest"][7:]).read_bytes()
    )

    with tarfile.open(fileobj=io.BytesIO(tree_bytes), mode="r:gz") as archive:
        members = archive.getmembers()
        names = [member.name for member in members]
        assert names == sorted(names)
        assert "catalogue.yaml" in names
        assert "eval/toy/main.py" in names
        for member in members:
            assert member.mtime == 0
            assert member.uid == 0
            assert member.gid == 0
            assert member.uname == ""
            assert member.gname == ""
        assert archive.extractfile("eval/toy/main.py").read() == (b"print('hello')\n")


def test_oci_round_trip_through_fake_registries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _catalogue(tmp_path / "catalogue")
    record, record_json, signature, public_pem = _release(root, tmp_path / "keys")
    layout = build_oci_layout(root, record_json, signature, tmp_path / "layout")
    public_registry = _FakeRegistry()
    internal_registry = _FakeRegistry()

    def route(method: str, url: str, **kwargs: object) -> _Response:
        host = urlsplit(url).netloc
        if host == "127.0.0.1:5001":
            return public_registry(method, url, **kwargs)
        if host == "127.0.0.1:5002":
            return internal_registry(method, url, **kwargs)
        raise AssertionError(f"unexpected host {host}")

    monkeypatch.setattr(distribution, "_request", route)
    digest = push_oci(layout, "http://127.0.0.1:5001", "acme/eval", "1.2.0")
    assert digest.startswith("sha256:")

    bundle = pull_oci(
        "http://127.0.0.1:5001",
        "acme/eval",
        "1.2.0",
        tmp_path / "public-pull",
    )
    assert _verify_bundle(bundle, public_pem) == record

    copied = copy_oci(
        "http://127.0.0.1:5001",
        "acme/eval",
        digest,
        "http://127.0.0.1:5002",
        "mirror/eval",
        "1.2.0",
    )
    assert copied == digest

    internal = pull_oci(
        "http://127.0.0.1:5002",
        "mirror/eval",
        digest,
        tmp_path / "internal-pull",
    )
    assert _verify_bundle(internal, public_pem) == record
    assert internal.record_json == bundle.record_json
    assert internal.signature == bundle.signature

    # Both registries hold the same manifest bytes under the digest.
    for registry in (public_registry, internal_registry):
        manifest = _manifest_for(
            registry,
            "acme/eval" if registry is public_registry else "mirror/eval",
            digest,
        )
        assert manifest["artifactType"] == (
            "application/vnd.granite-build.catalogue.v1"
        )
        _add_layer_blobs(registry, manifest)


def test_ensure_blob_201_without_location_checks_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b"blob"
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    heads = iter([404, 200])
    calls: list[str] = []

    def fake_request(
        method: str, url: str, *, allowed: tuple[int, ...] = (200,), **kwargs: object
    ) -> _Response:
        calls.append(method)
        if method == "HEAD":
            return _Response(next(heads))
        if method == "POST":
            return _Response(201)
        raise AssertionError(f"unexpected {method} {url}")

    monkeypatch.setattr(distribution, "_request", fake_request)
    distribution._ensure_blob("https://registry.example", "acme/eval", digest, data)

    assert calls == ["HEAD", "POST", "HEAD"]


def test_ensure_blob_201_without_location_raises_when_blob_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b"blob"
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    heads = iter([404, 404])

    def fake_request(
        method: str, url: str, *, allowed: tuple[int, ...] = (200,), **kwargs: object
    ) -> _Response:
        if method == "HEAD":
            return _Response(next(heads))
        if method == "POST":
            return _Response(201)
        raise AssertionError(f"unexpected {method} {url}")

    monkeypatch.setattr(distribution, "_request", fake_request)
    with pytest.raises(DistributionError, match="not available"):
        distribution._ensure_blob("https://registry.example", "acme/eval", digest, data)


def test_ensure_blob_201_with_location_uploads_like_202(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b"blob"
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    calls: list[tuple[str, str, dict[str, object]]] = []

    def fake_request(
        method: str, url: str, *, allowed: tuple[int, ...] = (200,), **kwargs: object
    ) -> _Response:
        calls.append((method, url, kwargs))
        if method == "HEAD":
            return _Response(404)
        if method == "POST":
            return _Response(
                201,
                headers={"Location": "/v2/acme/eval/blobs/uploads/upload-1"},
            )
        if method == "PUT":
            return _Response(201)
        raise AssertionError(f"unexpected {method} {url}")

    monkeypatch.setattr(distribution, "_request", fake_request)
    distribution._ensure_blob("https://registry.example", "acme/eval", digest, data)

    assert [call[0] for call in calls] == ["HEAD", "POST", "PUT"]
    assert urlsplit(calls[2][1]).path.endswith("/blobs/uploads/upload-1")
    assert parse_qs(urlsplit(calls[2][1]).query)["digest"] == [digest]
    assert calls[2][2]["data"] == data


def test_pull_oci_rejects_tampered_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _catalogue(tmp_path / "catalogue")
    _record, record_json, signature, _public = _release(root, tmp_path / "keys")
    layout = build_oci_layout(root, record_json, signature, tmp_path / "layout")
    registry = _FakeRegistry()
    monkeypatch.setattr(distribution, "_request", registry)
    push_oci(layout, "http://127.0.0.1:5001", "acme/eval", "1.2.0")

    manifest = _manifest_for(registry, "acme/eval", "1.2.0")
    tree_digest = manifest["layers"][0]["digest"]
    registry.blobs[tree_digest] = b"x" * len(registry.blobs[tree_digest])

    with pytest.raises(DistributionError, match="digest"):
        pull_oci(
            "http://127.0.0.1:5001",
            "acme/eval",
            "1.2.0",
            tmp_path / "pulled",
        )


@pytest.mark.parametrize(
    "member",
    [
        _regular("../escape")[0],
        _regular("/absolute")[0],
        tarfile.TarInfo("link"),
        tarfile.TarInfo("hardlink"),
        tarfile.TarInfo("device"),
        tarfile.TarInfo("fifo"),
    ],
)
def test_pull_oci_rejects_unsafe_tree_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    member: tarfile.TarInfo,
) -> None:
    if member.name == "link":
        member.type = tarfile.SYMTYPE
        member.linkname = "/etc/passwd"
        entries = [(member, b"")]
    elif member.name == "hardlink":
        member.type = tarfile.LNKTYPE
        member.linkname = "target"
        entries = [(member, b"")]
    elif member.name == "device":
        member.type = tarfile.CHRTYPE
        entries = [(member, b"")]
    elif member.name == "fifo":
        member.type = tarfile.FIFOTYPE
        entries = [(member, b"")]
    else:
        entries = [(member, b"payload")]
    tree_layer = _tree_tar_gz(entries)
    record_json = ReleaseRecord(
        catalogue="acme-eval",
        version="1.2.0",
        commit=_COMMIT,
        steps=(),
    ).to_canonical_json()
    registry, _digest_value = _fake_with_tree(tree_layer, record_json, "AAAA")
    monkeypatch.setattr(distribution, "_request", registry)

    with pytest.raises(DistributionError) as caught:
        pull_oci(
            "http://127.0.0.1:5001",
            "acme/eval",
            "1.2.0",
            tmp_path / "pulled",
        )

    assert member.name in str(caught.value)
    assert not (tmp_path / "escape").exists()


# ---------------------------------------------------------------------------
# URL policy


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/simple",
        "http://127.0.0.1.example.com/simple",
        "ftp://127.0.0.1/simple",
        "not a url",
    ],
)
def test_urls_must_be_https_or_local(url: str, tmp_path: Path) -> None:
    with pytest.raises(DistributionError):
        fetch_wheel(url, "gb-catalogue-acme-eval", "1.2.0", tmp_path)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# HTTP transport


def test_requests_use_environment_proxies_and_ca_without_netrc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    real_request = requests.Session.request

    def spy_request(
        self: requests.Session, method: str, url: str, **kwargs: object
    ) -> requests.Response:
        captured["trust_env"] = self.trust_env
        captured["auth"] = kwargs.get("auth")
        return real_request(self, method, url, **kwargs)

    def fake_send(
        self: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **kwargs: object,
    ) -> requests.Response:
        captured["verify"] = kwargs.get("verify")
        captured["proxies"] = kwargs.get("proxies")
        return _requests_response(200, b"ok", url=request.url)

    def no_netrc(url: str) -> None:
        raise AssertionError("netrc must not be consulted")

    monkeypatch.setattr(requests.Session, "request", spy_request)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    monkeypatch.setattr(requests.sessions, "get_netrc_auth", no_netrc)
    monkeypatch.setattr(
        requests.utils, "should_bypass_proxies", lambda url, no_proxy: False
    )
    monkeypatch.setattr(
        requests.utils,
        "getproxies",
        lambda: {"https": os.environ["HTTPS_PROXY"]},
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/tmp/internal-ca.pem")

    response = distribution._request("GET", "https://registry.internal.example/v2/")

    assert response.status_code == 200
    assert captured["trust_env"] is True
    assert captured["auth"] is distribution._no_netrc_auth
    assert captured["verify"] == "/tmp/internal-ca.pem"
    assert captured["proxies"] == {"https": "http://proxy.invalid:3128"}


def test_redirect_preparation_does_not_consult_netrc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        _requests_response(
            302,
            headers={"Location": "https://storage.example/blob"},
            url="https://registry.example/v2/blob",
        ),
        _requests_response(200, b"ok", url="https://storage.example/blob"),
    ]

    def fake_send(
        self: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **kwargs: object,
    ) -> requests.Response:
        return responses.pop(0)

    def no_netrc(url: str) -> None:
        raise AssertionError("netrc must not be consulted")

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    monkeypatch.setattr(requests.sessions, "get_netrc_auth", no_netrc)

    response = distribution._request(
        "GET",
        "https://registry.example/v2/blob",
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert response.content == b"ok"


def test_request_follows_up_to_three_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(
        [
            _Response(302, headers={"Location": "https://storage.example/1"}),
            _Response(302, headers={"Location": "https://storage.example/2"}),
            _Response(302, headers={"Location": "https://storage.example/3"}),
            _Response(200, b"data"),
        ]
    )
    monkeypatch.setattr(distribution.requests, "Session", lambda: session)

    response = distribution._request(
        "GET",
        "https://registry.example/v2/blob",
        follow_redirects=True,
    )

    assert response.content == b"data"
    assert session.urls == [
        "https://registry.example/v2/blob",
        "https://storage.example/1",
        "https://storage.example/2",
        "https://storage.example/3",
    ]


def test_malformed_redirect_location_is_a_distribution_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = _requests_response(
        302,
        headers={"Location": "http://[bad"},
        url="https://registry.example/v2/blob",
    )
    response.request = requests.Request(
        "GET", "https://registry.example/v2/blob"
    ).prepare()

    def fake_send(
        self: requests.adapters.HTTPAdapter,
        request: requests.PreparedRequest,
        **kwargs: object,
    ) -> requests.Response:
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)

    with pytest.raises(DistributionError, match="invalid redirect location"):
        distribution._request(
            "GET",
            "https://registry.example/v2/blob",
            follow_redirects=True,
        )


def test_request_refuses_a_fourth_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(
        [
            _Response(302, headers={"Location": f"https://storage.example/{i}"})
            for i in range(4)
        ]
    )
    monkeypatch.setattr(distribution.requests, "Session", lambda: session)

    with pytest.raises(DistributionError, match="more than 3 redirects"):
        distribution._request(
            "GET",
            "https://registry.example/v2/blob",
            follow_redirects=True,
        )
    assert len(session.urls) == 4


def test_request_refuses_redirects_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(
        [_Response(302, headers={"Location": "https://storage.example/blob"})]
    )
    monkeypatch.setattr(distribution.requests, "Session", lambda: session)

    with pytest.raises(DistributionError, match="unexpected redirect"):
        distribution._request("PUT", "https://registry.example/v2/blob")
    assert session.urls == ["https://registry.example/v2/blob"]


@pytest.mark.parametrize(
    ("location", "match"),
    [
        ("http://example.com/blob", "refusing URL"),
        ("", "without a Location"),
    ],
)
def test_request_rejects_invalid_redirect_locations(
    monkeypatch: pytest.MonkeyPatch, location: str, match: str
) -> None:
    session = _FakeSession([_Response(302, headers={"Location": location})])
    monkeypatch.setattr(distribution.requests, "Session", lambda: session)

    with pytest.raises(DistributionError, match=match):
        distribution._request(
            "GET",
            "https://registry.example/v2/blob",
            follow_redirects=True,
        )
    assert session.urls == ["https://registry.example/v2/blob"]


def test_only_blob_and_wheel_downloads_follow_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str, dict[str, object]]] = []
    wheel_name = "gb_catalogue_acme_eval-1.2.0-py3-none-any.whl"

    def fake_request(method: str, url: str, **kwargs: object) -> _Response:
        calls.append((method, url, kwargs))
        if url.endswith("/simple/gb-catalogue-acme-eval/"):
            return _Response(
                200,
                f'<a href="https://cdn.example/{wheel_name}">wheel</a>'.encode(),
            )
        if url.endswith(f"/{wheel_name}"):
            return _Response(200, b"wheel")
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(distribution, "_request", fake_request)
    fetch_wheel(
        "http://127.0.0.1:8081/simple",
        "gb-catalogue-acme-eval",
        "1.2.0",
        tmp_path / "downloaded",
    )

    assert calls[0][2].get("follow_redirects", False) is False
    assert calls[1][2].get("follow_redirects", False) is True

    data = b"blob"
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    blob_calls: list[dict[str, object]] = []

    def fake_blob_request(method: str, url: str, **kwargs: object) -> _Response:
        blob_calls.append(kwargs)
        return _Response(200, data)

    monkeypatch.setattr(distribution, "_request", fake_blob_request)
    distribution._fetch_blob(
        "https://registry.example",
        "acme/eval",
        {"digest": digest, "size": len(data)},
    )

    assert blob_calls[0].get("follow_redirects", False) is True


# ---------------------------------------------------------------------------
# Integration with the local demo services


_DEMO_ONLY = pytest.mark.skipif(
    os.environ.get("GB_DEMO_REGISTRIES") != "1",
    reason="set GB_DEMO_REGISTRIES=1 to use the local demo services",
)


@pytest.fixture(scope="module")
def demo_release(tmp_path_factory: pytest.TempPathFactory) -> dict:
    """Copy the demo catalogue, give it a unique version, and sign it."""
    if os.environ.get("GB_DEMO_REGISTRIES") != "1":
        pytest.skip("set GB_DEMO_REGISTRIES=1 to use the local demo services")
    root = tmp_path_factory.mktemp("demo-catalogue") / "acme-eval-steps"
    shutil.copytree(_DEMO_CATALOGUE, root)
    version = f"0.{int(time.time())}.0"
    manifest_path = root / "catalogue.yaml"
    manifest = yaml.safe_load(manifest_path.read_text())
    manifest["version"] = version
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False))

    key_dir = tmp_path_factory.mktemp("demo-keys")
    private_path = key_dir / "private.pem"
    public_path = key_dir / "public.pem"
    generate_keypair(private_path, public_path)
    record = build_release_record(root, _COMMIT)
    record_json = record.to_canonical_json()
    signature = sign_blob(record_json, private_path.read_bytes())
    return {
        "root": root,
        "record": record,
        "record_json": record_json,
        "signature": signature,
        "public_pem": public_path.read_bytes(),
        "version": version,
    }


@_DEMO_ONLY
def test_pypi_publish_fetch_verify(demo_release: dict, tmp_path: Path) -> None:
    wheel = build_wheel(
        demo_release["root"],
        demo_release["record_json"],
        demo_release["signature"],
        tmp_path / "dist",
    )
    publish_wheel(wheel, "http://127.0.0.1:8081/", "demo", "demo")

    fetched = fetch_wheel(
        "http://127.0.0.1:8081/simple",
        f"gb-catalogue-{demo_release['record'].catalogue}",
        demo_release["version"],
        tmp_path / "fetched",
    )

    assert fetched.name == wheel.name
    assert fetched.read_bytes() == wheel.read_bytes()
    bundle = unpack_wheel(fetched, tmp_path / "unpacked")
    assert _verify_bundle(bundle, demo_release["public_pem"]) == demo_release["record"]


@_DEMO_ONLY
def test_oci_push_copy_pull_verify(demo_release: dict, tmp_path: Path) -> None:
    layout = build_oci_layout(
        demo_release["root"],
        demo_release["record_json"],
        demo_release["signature"],
        tmp_path / "layout",
    )
    repository = "acme/eval-steps"
    digest = push_oci(
        layout,
        "http://127.0.0.1:5001",
        repository,
        demo_release["version"],
    )
    copied = copy_oci(
        "http://127.0.0.1:5001",
        repository,
        digest,
        "http://127.0.0.1:5002",
        repository,
        demo_release["version"],
    )
    assert copied == digest

    public_bundle = pull_oci(
        "http://127.0.0.1:5001",
        repository,
        digest,
        tmp_path / "public",
    )
    internal_bundle = pull_oci(
        "http://127.0.0.1:5002",
        repository,
        digest,
        tmp_path / "internal",
    )
    assert (
        _verify_bundle(public_bundle, demo_release["public_pem"])
        == demo_release["record"]
    )
    assert (
        _verify_bundle(internal_bundle, demo_release["public_pem"])
        == demo_release["record"]
    )
    assert public_bundle.record_json == internal_bundle.record_json
    assert public_bundle.signature == internal_bundle.signature
