#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for :mod:`gbcommon.catalogue.release`."""

import json
from pathlib import Path

import pytest
import yaml

from gbcommon.catalogue.contenthash import step_content_hash
from gbcommon.catalogue.release import (
    RELEASE_RECORD_SCHEMA,
    RELEASE_RECORD_SCHEMA_V1,
    CatalogueManifest,
    ReleaseError,
    ReleaseRecord,
    StepRecord,
    build_release_record,
    discover_steps,
    load_catalogue,
    verify_tree,
)

_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_IMAGE = "localhost:5001/acme/toy@sha256:" + "ab" * 32
_SOURCE = "https://git.example.com/acme/eval-steps"


def _write(path: Path, content: bytes | str) -> Path:
    """Write ``content`` to ``path``, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        content = content.encode("utf-8")
    path.write_bytes(content)
    return path


def _definition(
    name: str,
    major: int,
    shared_files: list[str] | None = None,
    description: str = "A test step.",
) -> str:
    """Render a minimal valid definition.yaml."""
    data: dict = {
        "name": name,
        "major": major,
        "description": description,
        "config": {"type": "object"},
    }
    if shared_files is not None:
        data["shared_files"] = shared_files
    return yaml.safe_dump(data, sort_keys=False)


def _catalogue(
    root: Path,
    name: str = "acme-eval",
    version: str = "1.2.0",
    requires: dict | None = None,
    images: dict | None = None,
) -> Path:
    """Create a catalogue root with a catalogue.yaml."""
    root.mkdir(parents=True, exist_ok=True)
    data: dict = {"name": name, "version": version}
    if requires is not None:
        data["requires"] = requires
    if images is not None:
        data["images"] = images
    _write(root / "catalogue.yaml", yaml.safe_dump(data, sort_keys=False))
    return root


def _step(
    root: Path,
    directory: str,
    major: int = 1,
    filename: str = "definition.yaml",
    shared_files: list[str] | None = None,
    implementation: str = "print('hello')\n",
) -> None:
    """Add a step definition and an implementation file to ``root``."""
    _write(
        root / directory / filename,
        _definition(directory, major, shared_files=shared_files),
    )
    _write(root / directory / "main.py", implementation)


# ---------------------------------------------------------------------------
# catalogue.yaml
# ---------------------------------------------------------------------------


def test_load_catalogue_minimal(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")

    manifest = load_catalogue(root)

    assert manifest == CatalogueManifest(
        name="acme-eval", version="1.2.0", requires={}, images={}
    )


def test_load_catalogue_requires_and_images(tmp_path: Path) -> None:
    root = _catalogue(
        tmp_path / "cat",
        requires={"gbserver": ">=1.8,<2"},
        images={"eval/toy": [_IMAGE]},
    )

    manifest = load_catalogue(root)

    assert manifest.requires == {"gbserver": ">=1.8,<2"}
    assert manifest.images == {"eval/toy": (_IMAGE,)}


@pytest.mark.parametrize(
    "name",
    ["Acme", "-acme", "acme_eval", "", "acme eval"],
)
def test_load_catalogue_rejects_bad_name(tmp_path: Path, name: str) -> None:
    root = _catalogue(tmp_path / "cat", name=name)

    with pytest.raises(ReleaseError, match="name"):
        load_catalogue(root)


@pytest.mark.parametrize("version", ["1.2", "1.2.3.4", "v1.2.3", "1.2.x"])
def test_load_catalogue_rejects_bad_version(tmp_path: Path, version: str) -> None:
    root = _catalogue(tmp_path / "cat", version=version)

    with pytest.raises(ReleaseError, match="version"):
        load_catalogue(root)


def test_load_catalogue_rejects_bad_specifier(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat", requires={"gbserver": "not a specifier"})

    with pytest.raises(ReleaseError, match="specifier"):
        load_catalogue(root)


def test_load_catalogue_rejects_bad_image(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat", images={"eval/toy": ["ubuntu:latest"]})

    with pytest.raises(ReleaseError, match="image"):
        load_catalogue(root)


def test_load_catalogue_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ReleaseError, match="catalogue.yaml"):
        load_catalogue(tmp_path)


# ---------------------------------------------------------------------------
# Step discovery
# ---------------------------------------------------------------------------


def test_discover_steps_single_and_multi_major(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")
    _step(root, "eval/multi", major=2, filename="definitions/2.yaml")
    _step(root, "eval/multi", major=1, filename="definitions/1.yaml")

    discovered = discover_steps(root)

    assert [(d.name, d.major) for _, d in discovered] == [
        ("eval/multi", 1),
        ("eval/multi", 2),
        ("eval/toy", 1),
    ]
    assert [directory for directory, _ in discovered] == [
        "eval/multi",
        "eval/multi",
        "eval/toy",
    ]


def test_discover_steps_name_must_match_directory(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _write(
        root / "eval/toy/definition.yaml",
        _definition("other/toy", 1),
    )

    with pytest.raises(ReleaseError, match="does not match"):
        discover_steps(root)


def test_discover_steps_duplicate_major(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy", major=1)
    _step(root, "eval/toy", major=1, filename="definitions/1.yaml")

    with pytest.raises(ReleaseError, match="duplicate"):
        discover_steps(root)


def test_discover_steps_skips_excluded_directories(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")
    _write(
        root / ".git/eval/hidden/definition.yaml",
        _definition("eval/hidden", 1),
    )
    _write(
        root / "eval/toy/__pycache__/hidden/definition.yaml",
        _definition("hidden", 1),
    )
    _write(
        root / ".pytest_cache/hidden/definition.yaml",
        _definition("hidden", 1),
    )

    discovered = discover_steps(root)

    assert [(d.name, d.major) for _, d in discovered] == [("eval/toy", 1)]


# ---------------------------------------------------------------------------
# Building records
# ---------------------------------------------------------------------------


def test_build_release_record(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat", images={"eval/toy": [_IMAGE]})
    _step(root, "eval/toy")

    record = build_release_record(root, _COMMIT)

    assert record.catalogue == "acme-eval"
    assert record.version == "1.2.0"
    assert record.commit == _COMMIT
    assert len(record.steps) == 1
    step = record.steps[0]
    assert step == StepRecord(
        name="eval/toy",
        major=1,
        dir="eval/toy",
        content_hash=step_content_hash(root, "eval/toy", (), (_IMAGE,)),
        images=(_IMAGE,),
    )


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        (
            "git+https://git.example.com/acme/eval-steps.git",
            "https://git.example.com/acme/eval-steps",
        ),
        (
            "git@git.example.com:acme/eval-steps.git",
            "https://git.example.com/acme/eval-steps",
        ),
        ("git+file:///srv/repos/acme.git", "file:///srv/repos/acme"),
        ("file:///srv/repos/acme", "file:///srv/repos/acme"),
    ],
)
def test_build_release_record_stores_canonical_source(
    tmp_path: Path, given: str, stored: str
) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")

    record = build_release_record(root, _COMMIT, source=given)

    assert record.source == stored
    assert json.loads(record.to_canonical_json())["schema"] == RELEASE_RECORD_SCHEMA
    assert ReleaseRecord.from_json(record.to_canonical_json()) == record


def test_build_release_record_rejects_bad_source(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")

    with pytest.raises(ReleaseError, match="source"):
        build_release_record(root, _COMMIT, source="https://git.example.com")


def test_build_release_record_multi_major_shares_hash(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/multi", major=1, filename="definitions/1.yaml")
    _step(root, "eval/multi", major=2, filename="definitions/2.yaml")

    record = build_release_record(root, _COMMIT)

    assert [step.major for step in record.steps] == [1, 2]
    assert record.steps[0].content_hash == record.steps[1].content_hash


def test_build_release_record_uses_shared_files(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _write(root / "shared/common.txt", "shared")
    _step(root, "eval/toy", shared_files=["shared/common.txt"])

    record = build_release_record(root, _COMMIT)

    assert record.steps[0].content_hash == step_content_hash(
        root, "eval/toy", ("shared/common.txt",), ()
    )


@pytest.mark.parametrize(
    "commit",
    ["", "0" * 39, "0" * 41, "A" * 40, "g" * 40, "0" * 39 + "\n"],
)
def test_build_release_record_rejects_bad_commit(tmp_path: Path, commit: str) -> None:
    root = _catalogue(tmp_path / "cat")

    with pytest.raises(ReleaseError, match="commit"):
        build_release_record(root, commit)


# ---------------------------------------------------------------------------
# Canonical JSON
# ---------------------------------------------------------------------------


def _record(steps: tuple[StepRecord, ...] = ()) -> ReleaseRecord:
    """Build a record with the given steps."""
    return ReleaseRecord(
        catalogue="acme-eval",
        version="1.2.0",
        commit=_COMMIT,
        steps=steps,
        source=_SOURCE,
    )


def _step_record(name: str, major: int = 1, **overrides: object) -> StepRecord:
    """Build a step record with valid defaults."""
    fields: dict = {
        "name": name,
        "major": major,
        "dir": name,
        "content_hash": "sha256:" + "12" * 32,
        "images": (),
    }
    fields.update(overrides)
    return StepRecord(**fields)


def test_canonical_json_is_byte_stable() -> None:
    record = _record(
        (
            _step_record("eval/toy", images=(_IMAGE,)),
            _step_record("eval/other", major=2),
        )
    )

    first = record.to_canonical_json()
    second = record.to_canonical_json()

    assert first == second
    assert json.loads(first) == {
        "schema": RELEASE_RECORD_SCHEMA,
        "catalogue": "acme-eval",
        "version": "1.2.0",
        "commit": _COMMIT,
        "source": _SOURCE,
        "steps": [
            {
                "name": "eval/other",
                "major": 2,
                "dir": "eval/other",
                "content_hash": "sha256:" + "12" * 32,
                "images": [],
            },
            {
                "name": "eval/toy",
                "major": 1,
                "dir": "eval/toy",
                "content_hash": "sha256:" + "12" * 32,
                "images": [_IMAGE],
            },
        ],
    }


def test_canonical_json_is_key_order_independent() -> None:
    first = _record((_step_record("eval/toy"),))
    second = ReleaseRecord(
        steps=(_step_record("eval/toy"),),
        source=_SOURCE,
        commit=_COMMIT,
        version="1.2.0",
        catalogue="acme-eval",
    )

    assert first.to_canonical_json() == second.to_canonical_json()


def test_canonical_json_sorts_steps() -> None:
    record = _record(
        (
            _step_record("zeta", major=1),
            _step_record("alpha", major=2),
            _step_record("alpha", major=1),
        )
    )

    steps = json.loads(record.to_canonical_json())["steps"]

    assert [(step["name"], step["major"]) for step in steps] == [
        ("alpha", 1),
        ("alpha", 2),
        ("zeta", 1),
    ]


def test_canonical_json_is_utf8_not_ascii_escaped() -> None:
    image = "registry.example/é@sha256:" + "ab" * 32
    record = _record((_step_record("eval/toy", images=(image,)),))

    encoded = record.to_canonical_json()

    assert "é".encode() in encoded
    assert b"\\u00e9" not in encoded


def test_from_json_round_trip() -> None:
    record = _record(
        (
            _step_record("eval/other", major=2),
            _step_record("eval/toy", images=(_IMAGE,)),
        )
    )

    assert ReleaseRecord.from_json(record.to_canonical_json()) == record


def test_canonical_json_v2_exact_bytes() -> None:
    """The signed bytes of a v2 record: sorted keys, compact, source included."""
    record = _record((_step_record("eval/toy"),))

    assert record.to_canonical_json() == (
        b'{"catalogue":"acme-eval","commit":"' + _COMMIT.encode() + b'",'
        b'"schema":"gb-release-record/v2",'
        b'"source":"https://git.example.com/acme/eval-steps",'
        b'"steps":[{"content_hash":"sha256:' + b"12" * 32 + b'",'
        b'"dir":"eval/toy","images":[],"major":1,"name":"eval/toy"}],'
        b'"version":"1.2.0"}'
    )


def test_v2_round_trip_keeps_bytes() -> None:
    data = _record((_step_record("eval/toy", images=(_IMAGE,)),)).to_canonical_json()

    parsed = ReleaseRecord.from_json(data)

    assert parsed.source == _SOURCE
    assert parsed.to_canonical_json() == data


def _v1_bytes() -> bytes:
    return json.dumps(
        {
            "schema": RELEASE_RECORD_SCHEMA_V1,
            "catalogue": "acme-eval",
            "version": "1.2.0",
            "commit": _COMMIT,
            "steps": [],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def test_v1_parses_without_source_and_keeps_its_bytes() -> None:
    """A v1 record parses with source="" and encodes back to its v1 bytes,
    so a signature over the v1 bytes still verifies after a round trip."""
    data = _v1_bytes()

    parsed = ReleaseRecord.from_json(data)

    assert parsed.source == ""
    assert parsed.to_canonical_json() == data


def test_v1_with_source_key_is_refused() -> None:
    obj = json.loads(_v1_bytes())
    obj["source"] = _SOURCE

    with pytest.raises(ReleaseError, match="unknown key 'source'"):
        ReleaseRecord.from_json(json.dumps(obj).encode())


@pytest.mark.parametrize(
    "mutate",
    [
        lambda obj: {**obj, "source": ""},
        lambda obj: {**obj, "source": 3},
        lambda obj: {key: value for key, value in obj.items() if key != "source"},
        # Not canonical: the release CLI stores git+https://.../repo.git as
        # https://.../repo, and a record must carry that form.
        lambda obj: {
            **obj,
            "source": "git+https://git.example.com/acme/eval-steps.git",
        },
        lambda obj: {**obj, "source": "https://git.example.com"},
    ],
)
def test_from_json_bad_source(mutate: object) -> None:
    valid = json.loads(_record().to_canonical_json())

    with pytest.raises(ReleaseError, match="source"):
        ReleaseRecord.from_json(json.dumps(mutate(valid)).encode())


@pytest.mark.parametrize(
    "mutate",
    [
        lambda obj: b"not json",
        lambda obj: b"[]",
        lambda obj: {**obj, "schema": "other/v1"},
        lambda obj: {key: value for key, value in obj.items() if key != "commit"},
        lambda obj: {**obj, "commit": "ABC"},
        lambda obj: {**obj, "version": "1.2"},
        lambda obj: {**obj, "catalogue": "Acme"},
        lambda obj: {**obj, "steps": {}},
        lambda obj: {**obj, "extra": "nope"},
        lambda obj: {**obj, "steps": [{"name": "eval/toy"}]},
        lambda obj: {
            **obj,
            "steps": [
                {
                    "name": "eval/toy",
                    "major": True,
                    "dir": "eval/toy",
                    "content_hash": "sha256:" + "12" * 32,
                    "images": [],
                }
            ],
        },
        lambda obj: {
            **obj,
            "steps": [
                {
                    "name": "eval/toy",
                    "major": 1,
                    "dir": "../escape",
                    "content_hash": "sha256:" + "12" * 32,
                    "images": [],
                }
            ],
        },
        lambda obj: {
            **obj,
            "steps": [
                {
                    "name": "eval/toy",
                    "major": 1,
                    "dir": "eval/toy",
                    "content_hash": "md5:abc",
                    "images": [],
                }
            ],
        },
        lambda obj: {
            **obj,
            "steps": [
                {
                    "name": "eval/toy",
                    "major": 1,
                    "dir": "eval/toy",
                    "content_hash": "sha256:" + "12" * 32,
                    "images": ["ubuntu:latest"],
                }
            ],
        },
        lambda obj: {
            **obj,
            "steps": [
                {
                    "name": "eval/toy",
                    "major": 1,
                    "dir": "eval/toy",
                    "content_hash": "sha256:" + "12" * 32,
                    "images": [],
                },
                {
                    "name": "eval/toy",
                    "major": 1,
                    "dir": "eval/toy",
                    "content_hash": "sha256:" + "34" * 32,
                    "images": [],
                },
            ],
        },
    ],
)
def test_from_json_bad_input(mutate: object) -> None:
    valid = {
        "schema": RELEASE_RECORD_SCHEMA,
        "catalogue": "acme-eval",
        "version": "1.2.0",
        "commit": _COMMIT,
        "source": _SOURCE,
        "steps": [],
    }
    mutated = mutate(valid)
    data = mutated if isinstance(mutated, bytes) else json.dumps(mutated).encode()

    with pytest.raises(ReleaseError):
        ReleaseRecord.from_json(data)


def test_step_lookup() -> None:
    record = _record((_step_record("eval/toy", major=1),))

    assert record.step("eval/toy", 1).name == "eval/toy"
    with pytest.raises(KeyError):
        record.step("eval/toy", 2)


# ---------------------------------------------------------------------------
# Tree verification
# ---------------------------------------------------------------------------


def test_verify_tree_accepts_matching_tree(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")
    record = build_release_record(root, _COMMIT)

    assert verify_tree(root, record) is None


def test_verify_tree_detects_changed_file(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")
    record = build_release_record(root, _COMMIT)
    _write(root / "eval/toy/main.py", "print('tampered')\n")

    with pytest.raises(ReleaseError, match="eval/toy@1"):
        verify_tree(root, record)


def test_verify_tree_detects_missing_step(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")
    _step(root, "eval/other")
    record = build_release_record(root, _COMMIT)
    (root / "eval/other/definition.yaml").unlink()

    with pytest.raises(ReleaseError, match="missing"):
        verify_tree(root, record)


def test_verify_tree_can_check_a_subset(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")
    _step(root, "eval/other")
    record = build_release_record(root, _COMMIT)
    _write(root / "eval/other/main.py", "print('tampered')\n")

    assert verify_tree(root, record, steps=[("eval/toy", 1)]) is None
    with pytest.raises(ReleaseError, match="eval/other@1"):
        verify_tree(root, record, steps=[("eval/other", 1)])


def test_verify_tree_rejects_step_not_in_record(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")
    record = build_release_record(root, _COMMIT)

    with pytest.raises(ReleaseError, match="not in the release record"):
        verify_tree(root, record, steps=[("eval/unknown", 1)])


def test_verify_tree_detects_manifest_image_mismatch(tmp_path: Path) -> None:
    root = _catalogue(tmp_path / "cat", images={"eval/toy": [_IMAGE]})
    _step(root, "eval/toy")
    record = build_release_record(root, _COMMIT)
    other_image = "localhost:5001/acme/toy@sha256:" + "cd" * 32
    _catalogue(root, images={"eval/toy": [other_image]})

    with pytest.raises(ReleaseError, match="eval/toy@1.*catalogue.yaml images differ"):
        verify_tree(root, record)


@pytest.mark.parametrize(
    ("name", "version", "match"),
    [
        ("other-eval", "1.2.0", "name"),
        ("acme-eval", "9.9.9", "version"),
    ],
)
def test_verify_tree_rejects_manifest_identity_mismatch(
    tmp_path: Path, name: str, version: str, match: str
) -> None:
    root = _catalogue(tmp_path / "cat")
    _step(root, "eval/toy")
    record = build_release_record(root, _COMMIT)
    _catalogue(root, name=name, version=version)

    with pytest.raises(ReleaseError, match=match):
        verify_tree(root, record)
