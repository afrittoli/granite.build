#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Unit tests for :mod:`gbcommon.catalogue.contenthash`.

The content hash is the release identity of a step: equal hashes mean the same
code, a changed hash means the step changed. These tests pin down determinism
(across roots, creation order and mtimes), unambiguous framing, symlink and
exclude handling, the fixed error contract, and image digests.
"""

import hashlib
import io
import os
import re
from pathlib import Path

import pytest

from gbcommon.catalogue.contenthash import ContentHashError, step_content_hash

_SHA256_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_IMAGE = "registry.example.com/team/image@sha256:" + "1" * 64
_OTHER_IMAGE = "registry.example.com/team/image@sha256:" + "2" * 64
_requires_mkfifo = pytest.mark.skipif(
    not hasattr(os, "mkfifo"), reason="os.mkfifo is not available on this platform"
)


def _write(path: Path, content: bytes | str) -> Path:
    """Write ``content`` to ``path``, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    return path


def _root_with(
    tmp_path: Path, files: dict[str, bytes | str], name: str = "catalogue"
) -> Path:
    """Create ``tmp_path/name`` and populate it with ``files`` in order."""
    root = tmp_path / name
    root.mkdir()
    for rel_path, content in files.items():
        _write(root / rel_path, content)
    return root


# ---------------------------------------------------------------------------
# Determinism and framing
# ---------------------------------------------------------------------------


def test_returns_sha256_prefixed_hex_digest(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})

    digest = step_content_hash(root, "step")

    assert _SHA256_DIGEST.match(digest)


def test_same_tree_in_different_roots_hashes_the_same(tmp_path: Path) -> None:
    files = {"step/a.txt": "one", "step/nested/b.txt": "two"}
    first = _root_with(tmp_path, files, "first")
    second = _root_with(tmp_path, files, "second")

    assert step_content_hash(first, "step") == step_content_hash(second, "step")


def test_creation_order_does_not_change_hash(tmp_path: Path) -> None:
    forward = tmp_path / "forward"
    backward = tmp_path / "backward"
    forward.mkdir()
    backward.mkdir()
    entries = [
        ("step/a.txt", "1"),
        ("step/b.txt", "2"),
        ("step/z/c.txt", "3"),
        ("step/z/a.txt", "4"),
    ]

    for rel_path, content in entries:
        _write(forward / rel_path, content)
    for rel_path, content in reversed(entries):
        _write(backward / rel_path, content)

    assert step_content_hash(forward, "step") == step_content_hash(backward, "step")


def test_mtime_does_not_change_hash(tmp_path: Path) -> None:
    first = _root_with(tmp_path, {"step/a.txt": "same"}, "first")
    second = _root_with(tmp_path, {"step/a.txt": "same"}, "second")
    os.utime(first / "step/a.txt", (1_000_000, 1_000_000))
    os.utime(second / "step/a.txt", (2_000_000, 2_000_000))

    assert step_content_hash(first, "step") == step_content_hash(second, "step")


def test_changed_file_content_changes_hash(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "one"})
    before = step_content_hash(root, "step")

    _write(root / "step/a.txt", "two")

    assert step_content_hash(root, "step") != before


def test_renamed_file_with_same_content_changes_hash(tmp_path: Path) -> None:
    first = _root_with(tmp_path, {"step/a.txt": "same"}, "first")
    second = _root_with(tmp_path, {"step/b.txt": "same"}, "second")

    assert step_content_hash(first, "step") != step_content_hash(second, "step")


def test_path_content_framing_is_unambiguous(tmp_path: Path) -> None:
    # Without length-prefixed paths, "a" + "bc" and "ab" + "c" would collide.
    first = _root_with(tmp_path, {"step/a": "bc"}, "first")
    second = _root_with(tmp_path, {"step/ab": "c"}, "second")

    assert step_content_hash(first, "step") != step_content_hash(second, "step")


def test_hash_matches_hand_built_byte_stream(tmp_path: Path) -> None:
    # Golden test: build the exact hash input from the spec's framing rules,
    # so that dropping any length prefix changes the expected digest.
    root = _root_with(tmp_path, {"s/a": b"x"})
    os.chmod(root / "s/a", 0o644)
    image = "r/i@sha256:" + "0" * 64
    image_bytes = image.encode("utf-8")

    stream = b"gb-step-content-v1\n"
    stream += b"dir\n"
    stream += b"f"
    stream += (3).to_bytes(8, "big") + b"s/a"
    stream += b"-"
    stream += (1).to_bytes(8, "big") + b"x"
    stream += b"shared\n"
    stream += b"images\n"
    stream += len(image_bytes).to_bytes(8, "big") + image_bytes
    expected = "sha256:" + hashlib.sha256(stream).hexdigest()

    assert step_content_hash(root, "s", image_digests=[image]) == expected


# ---------------------------------------------------------------------------
# File metadata: execute bit, empty files, empty directories
# ---------------------------------------------------------------------------


def test_execute_bit_changes_hash(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/run.sh": "#!/bin/sh\n"})
    before = step_content_hash(root, "step")

    os.chmod(root / "step/run.sh", 0o755)

    assert step_content_hash(root, "step") != before


def test_non_execute_permission_bits_do_not_change_hash(tmp_path: Path) -> None:
    first = _root_with(tmp_path, {"step/a.txt": "same"}, "first")
    second = _root_with(tmp_path, {"step/a.txt": "same"}, "second")
    os.chmod(first / "step/a.txt", 0o600)
    os.chmod(second / "step/a.txt", 0o644)

    assert step_content_hash(first, "step") == step_content_hash(second, "step")


def test_empty_file_is_hashed(tmp_path: Path) -> None:
    empty_dir = _root_with(tmp_path, {}, "empty_dir")
    (empty_dir / "step").mkdir()
    with_empty_file = _root_with(tmp_path, {"step/a.txt": b""}, "with_file")

    empty_dir_hash = step_content_hash(empty_dir, "step")
    with_empty_file_hash = step_content_hash(with_empty_file, "step")

    assert empty_dir_hash != with_empty_file_hash


def test_empty_directory_does_not_change_hash(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    before = step_content_hash(root, "step")

    (root / "step/empty").mkdir()

    assert step_content_hash(root, "step") == before


def test_nested_step_dir_is_hashed(tmp_path: Path) -> None:
    files = {"eval/unitxt/a.txt": "one", "eval/unitxt/nested/b.txt": "two"}
    first = _root_with(tmp_path, files, "first")
    second = _root_with(tmp_path, files, "second")

    first_hash = step_content_hash(first, "eval/unitxt")
    second_hash = step_content_hash(second, "eval/unitxt")
    assert first_hash == second_hash

    _write(first / "eval/unitxt/nested/b.txt", "changed")

    assert step_content_hash(first, "eval/unitxt") != second_hash


# ---------------------------------------------------------------------------
# Symlinks
# ---------------------------------------------------------------------------


def test_symlink_target_string_is_hashed(tmp_path: Path) -> None:
    files = {"step/a.txt": "same", "step/b.txt": "same"}
    first = _root_with(tmp_path, files, "first")
    second = _root_with(tmp_path, files, "second")
    (first / "step/link").symlink_to("a.txt")
    (second / "step/link").symlink_to("b.txt")

    assert step_content_hash(first, "step") != step_content_hash(second, "step")


def test_symlink_target_encoding_does_not_use_os_fsencode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    (root / "step/link").symlink_to("tärget")
    expected = step_content_hash(root, "step")

    def _fail_fsencode(value: object) -> bytes:
        raise AssertionError("os.fsencode must not be used for symlink targets")

    monkeypatch.setattr(os, "fsencode", _fail_fsencode)

    assert step_content_hash(root, "step") == expected


def test_symlink_target_is_not_followed(tmp_path: Path) -> None:
    root = tmp_path / "catalogue"
    _write(root / "step/a.txt", "x")
    _write(root / "target.txt", "one")
    (root / "step/link").symlink_to("../target.txt")
    before = step_content_hash(root, "step")

    # target.txt lives outside step_dir and is not shared: if the link were
    # followed, changing it would change the step hash.
    _write(root / "target.txt", "two")

    assert step_content_hash(root, "step") == before


def test_symlink_entry_differs_from_regular_file_with_same_bytes(
    tmp_path: Path,
) -> None:
    # Same path ("step/x"), same bytes ("target"); only the type byte differs.
    regular = _root_with(
        tmp_path, {"step/target": "body", "step/x": "target"}, "regular"
    )
    linked = _root_with(tmp_path, {"step/target": "body"}, "linked")
    (linked / "step/x").symlink_to("target")

    assert step_content_hash(regular, "step") != step_content_hash(linked, "step")


# ---------------------------------------------------------------------------
# Non-regular files
# ---------------------------------------------------------------------------


@_requires_mkfifo
def test_fifo_in_step_dir_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    os.mkfifo(root / "step/pipe")

    with pytest.raises(ContentHashError) as excinfo:
        step_content_hash(root, "step")

    assert "step/pipe" in str(excinfo.value)


@_requires_mkfifo
def test_fifo_in_shared_directory_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x", "shared/keep.txt": "y"})
    os.mkfifo(root / "shared/pipe")

    with pytest.raises(ContentHashError) as excinfo:
        step_content_hash(root, "step", shared_files=["shared"])

    assert "shared/pipe" in str(excinfo.value)


@_requires_mkfifo
def test_fifo_as_shared_path_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    os.mkfifo(root / "pipe")

    with pytest.raises(ContentHashError) as excinfo:
        step_content_hash(root, "step", shared_files=["pipe"])

    assert "pipe" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Excludes
# ---------------------------------------------------------------------------


def test_default_excludes_skip_caches_and_os_noise(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.py": "print('x')\n"})
    before = step_content_hash(root, "step")

    _write(root / "step/__pycache__/a.cpython-311.pyc", b"\x00bytecode")
    _write(root / "step/.pytest_cache/CACHEDIR.TAG", "cache")
    _write(root / "step/.DS_Store", b"\x00\x01")
    _write(root / "step/legacy.pyc", b"\x00legacy")

    assert step_content_hash(root, "step") == before


def test_custom_exclude_pattern_matches_nested_component(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    before = step_content_hash(root, "step", excludes=("*.log",))

    _write(root / "step/sub/debug.log", "noise")

    assert step_content_hash(root, "step", excludes=("*.log",)) == before


def test_excluded_directory_contents_are_skipped(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    before = step_content_hash(root, "step", excludes=("vendor",))

    _write(root / "step/vendor/lib.py", "vendored")

    assert step_content_hash(root, "step", excludes=("vendor",)) == before


# ---------------------------------------------------------------------------
# Shared files and directories
# ---------------------------------------------------------------------------


def test_shared_file_is_hashed(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x", "shared.txt": "one"})
    before = step_content_hash(root, "step", shared_files=["shared.txt"])

    _write(root / "shared.txt", "two")

    assert step_content_hash(root, "step", shared_files=["shared.txt"]) != before


def test_shared_directory_is_hashed_recursively(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x", "shared/base.txt": "one"})
    first = step_content_hash(root, "step", shared_files=["shared"])

    _write(root / "shared/nested/deep.txt", "added")
    second = step_content_hash(root, "step", shared_files=["shared"])
    assert second != first

    _write(root / "shared/base.txt", "changed")
    assert step_content_hash(root, "step", shared_files=["shared"]) != second


@pytest.mark.parametrize("shared", [("step/a.txt",), ("step",)])
def test_shared_path_inside_step_dir_is_hashed_once(
    tmp_path: Path, shared: tuple[str, ...]
) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    without_shared = step_content_hash(root, "step")

    assert step_content_hash(root, "step", shared_files=shared) == without_shared


def test_missing_shared_path_inside_step_dir_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})

    with pytest.raises(ContentHashError) as excinfo:
        step_content_hash(root, "step", shared_files=["step/missing.txt"])

    assert "step/missing.txt" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Image digests
# ---------------------------------------------------------------------------


def test_image_order_and_duplicates_do_not_change_hash(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    forward = step_content_hash(root, "step", image_digests=[_IMAGE, _OTHER_IMAGE])
    reverse = step_content_hash(
        root, "step", image_digests=[_OTHER_IMAGE, _IMAGE, _IMAGE]
    )

    assert forward == reverse


def test_image_digest_changes_hash(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})

    with_first = step_content_hash(root, "step", image_digests=[_IMAGE])
    with_other = step_content_hash(root, "step", image_digests=[_OTHER_IMAGE])

    assert with_first != with_other


@pytest.mark.parametrize(
    "reference",
    [
        "registry.example.com/team/image:latest",
        "registry.example.com/team/image@sha256:abc",
        "registry.example.com/team/image@sha256:" + "A" * 64,
        "registry.example.com/team/image@sha256:" + "g" * 64,
        "registry.example.com/team/image@md5:" + "a" * 64,
        "registry.example.com/team image@sha256:" + "a" * 64,
        "@sha256:" + "a" * 64,
    ],
)
def test_invalid_image_reference_raises(tmp_path: Path, reference: str) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})

    with pytest.raises(ContentHashError) as excinfo:
        step_content_hash(root, "step", image_digests=[reference])

    assert reference in str(excinfo.value)


# ---------------------------------------------------------------------------
# Errors: missing, non-directory, traversal and escaping paths
# ---------------------------------------------------------------------------


def test_content_hash_error_is_a_value_error() -> None:
    assert issubclass(ContentHashError, ValueError)


def test_missing_step_dir_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})

    with pytest.raises(ContentHashError):
        step_content_hash(root, "does-not-exist")


def test_step_dir_that_is_a_file_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})

    with pytest.raises(ContentHashError):
        step_content_hash(root, "step/a.txt")


def test_missing_shared_path_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})

    with pytest.raises(ContentHashError):
        step_content_hash(root, "step", shared_files=["does-not-exist.txt"])


@pytest.mark.parametrize("kind", ["step", "shared"])
def test_absolute_paths_are_rejected(tmp_path: Path, kind: str) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    absolute = str((root / "step").resolve())

    with pytest.raises(ContentHashError):
        if kind == "step":
            step_content_hash(root, absolute)
        else:
            step_content_hash(root, "step", shared_files=[absolute])


@pytest.mark.parametrize("kind", ["step", "shared"])
def test_dotdot_paths_are_rejected(tmp_path: Path, kind: str) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})

    with pytest.raises(ContentHashError):
        if kind == "step":
            step_content_hash(root, "step/../step")
        else:
            step_content_hash(root, "step", shared_files=["step/../step/a.txt"])


def test_step_dir_symlink_escaping_root_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    outside = tmp_path / "outside"
    _write(outside / "a.txt", "y")
    (root / "step-link").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ContentHashError):
        step_content_hash(root, "step-link")


def test_shared_path_symlink_escaping_root_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    outside = _write(tmp_path / "outside.txt", "y")
    (root / "shared-link").symlink_to(outside)

    with pytest.raises(ContentHashError):
        step_content_hash(root, "step", shared_files=["shared-link"])


def test_symlink_inside_step_tree_escaping_root_raises(tmp_path: Path) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    _write(tmp_path / "outside.txt", "y")
    (root / "step/escape-link").symlink_to("../../outside.txt")

    with pytest.raises(ContentHashError) as excinfo:
        step_content_hash(root, "step")

    assert "escape-link" in str(excinfo.value)


def test_file_that_grows_while_being_hashed_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _root_with(tmp_path, {"step/a.txt": "x"})
    target = root / "step/a.txt"
    real_open = open

    def _growing_open(file, mode="r", *args, **kwargs):
        # stat() reported one byte; by the time the file is read it yields two.
        if mode == "rb" and Path(file) == target:
            return io.BytesIO(b"xy")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", _growing_open)

    with pytest.raises(ContentHashError) as excinfo:
        step_content_hash(root, "step")

    assert "step/a.txt" in str(excinfo.value)
