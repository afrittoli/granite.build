#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Tests for :mod:`gbcommon.catalogue.lockfile`."""

from pathlib import Path

import pytest
import yaml

from gbcommon.catalogue.contenthash import step_content_hash
from gbcommon.catalogue.lockfile import (
    LockEntry,
    LockError,
    LockFile,
    LockHit,
    dump_lock,
    parse_lock,
    parse_ref,
    update,
)

_REF = "acme:eval/score@2"
_OTHER_REF = "acme:eval/judge@1"
_VERSION = "2.4.1"
_COMMIT = "ab" * 20
_CONTENT_HASH = "sha256:" + "cd" * 32
_REPOSITORY = "https://github.com/acme/eval-steps.git"


def _entry(**overrides: object) -> dict:
    """A valid lock entry mapping, with optional overrides."""
    data: dict = {
        "version": _VERSION,
        "commit": _COMMIT,
        "content_hash": _CONTENT_HASH,
        "repository": _REPOSITORY,
    }
    data.update(overrides)
    return data


def _lock_data(**overrides: object) -> dict:
    """A valid lock file mapping, with optional overrides."""
    data: dict = {
        "version": 1,
        "steps": {_REF: _entry()},
    }
    data.update(overrides)
    return data


def _lock(steps: "dict[str, LockEntry] | None" = None) -> LockFile:
    """A valid lock, built from optional ``(ref, entry)`` pairs."""
    if steps is None:
        return parse_lock(_lock_data())
    return parse_lock(
        {
            "version": 1,
            "steps": {
                ref: {
                    "version": entry.version,
                    "commit": entry.commit,
                    "content_hash": entry.content_hash,
                    "repository": entry.repository,
                }
                for ref, entry in steps.items()
            },
        }
    )


def _hit(ref: str = _REF, **overrides: object) -> LockHit:
    """A valid resolution hit, with optional overrides."""
    fields: dict = {
        "ref": ref,
        "version": _VERSION,
        "commit": _COMMIT,
        "content_hash": _CONTENT_HASH,
        "repository": _REPOSITORY,
    }
    fields.update(overrides)
    return LockHit(**fields)


# ---------------------------------------------------------------------------
# parse_ref
# ---------------------------------------------------------------------------


def test_parse_ref() -> None:
    assert parse_ref("acme:eval/score@2") == ("acme", "eval/score", 2)
    assert parse_ref("gb:train/sft/lora@17") == ("gb", "train/sft/lora", 17)


@pytest.mark.parametrize(
    "ref, field",
    [
        ("eval/score@2", "ref"),  # no namespace
        ("acme:eval/score", "ref"),  # no major
        ("acme:eval/score@", "major"),  # empty major
        ("acme:@2", "step"),  # empty step
        (":eval/score@2", "namespace"),  # empty namespace
        ("Acme:eval/score@2", "namespace"),  # uppercase namespace
        ("acme:Eval/score@2", "step"),  # uppercase step
        ("acme:eval//score@2", "step"),  # empty step segment
        ("acme:eval/score/@2", "step"),  # trailing step separator
        ("acme:eval/score@2:extra", "major"),  # extra colon
        ("acme:eval@1/score@2", "step"),  # '@' inside the step name
        ("acme:eval/score@0", "major"),  # major zero
        ("acme:eval/score@02", "major"),  # leading zero
        ("acme:eval/score@2x", "major"),  # trailing junk
        ("acme:eval/score@-1", "major"),  # negative
        (123, "ref"),  # not a string
    ],
)
def test_parse_ref_rejects_malformed_references(ref: object, field: str) -> None:
    with pytest.raises(LockError, match=rf"{field}:"):
        parse_ref(ref)


def test_parse_ref_error_names_the_field() -> None:
    with pytest.raises(LockError) as excinfo:
        parse_ref("acme:eval/score@02")
    message = str(excinfo.value)
    assert "major" in message
    assert "02" in message


# ---------------------------------------------------------------------------
# parse_lock
# ---------------------------------------------------------------------------


def test_parse_lock() -> None:
    lock = parse_lock(_lock_data())
    assert lock.version == 1
    assert set(lock.steps) == {_REF}
    entry = lock.steps[_REF]
    assert entry == LockEntry(
        version=_VERSION,
        commit=_COMMIT,
        content_hash=_CONTENT_HASH,
        repository=_REPOSITORY,
    )


def test_parse_lock_empty_steps() -> None:
    lock = parse_lock({"version": 1, "steps": {}})
    assert lock.steps == {}


def test_parse_lock_reads_dumped_document() -> None:
    text = dump_lock(_lock())
    assert parse_lock(yaml.safe_load(text)) == _lock()


def test_parse_lock_accepts_flow_style_entry() -> None:
    text = (
        "version: 1\n"
        "steps:\n"
        f"  {_REF}: {{version: {_VERSION}, commit: {_COMMIT}, "
        f"content_hash: {_CONTENT_HASH}, repository: {_REPOSITORY}}}\n"
    )
    assert parse_lock(yaml.safe_load(text)) == _lock()


def test_parse_lock_requires_a_mapping() -> None:
    with pytest.raises(LockError, match="expected a mapping"):
        parse_lock([_lock_data()])


def test_parse_lock_rejects_unknown_top_level_key() -> None:
    with pytest.raises(LockError, match="extra: unknown key"):
        parse_lock(_lock_data(extra="no"))


def test_parse_lock_version_field() -> None:
    with pytest.raises(LockError, match=r"version: missing"):
        parse_lock({"steps": {}})
    for bad in ("1", True, 1.0):
        with pytest.raises(LockError, match=r"version: must be the integer 1"):
            parse_lock(_lock_data(version=bad))
    with pytest.raises(LockError, match=r"version: unsupported lock version"):
        parse_lock(_lock_data(version=2))


def test_parse_lock_steps_field() -> None:
    with pytest.raises(LockError, match=r"steps: missing"):
        parse_lock({"version": 1})
    with pytest.raises(LockError, match=r"steps: must be a mapping"):
        parse_lock(_lock_data(steps=[_entry()]))


@pytest.mark.parametrize(
    "ref",
    [
        "eval/score@2",
        "acme:eval/score",
        "Acme:eval/score@2",
        "acme:Eval/score@2",
        "acme:eval/score@02",
        "acme:eval/score@0",
    ],
)
def test_parse_lock_rejects_malformed_references(ref: str) -> None:
    with pytest.raises(LockError):
        parse_lock(_lock_data(steps={ref: _entry()}))


def test_parse_lock_rejects_non_string_reference() -> None:
    with pytest.raises(LockError, match=r"steps\.123"):
        parse_lock(_lock_data(steps={123: _entry()}))


def test_parse_lock_entry_structure() -> None:
    with pytest.raises(LockError, match=rf"steps\.{_REF}: expected a mapping"):
        parse_lock(_lock_data(steps={_REF: "no"}))
    with pytest.raises(LockError, match="unknown key"):
        parse_lock(_lock_data(steps={_REF: _entry(extra="no")}))
    with pytest.raises(LockError, match="commit: missing"):
        entry = _entry()
        del entry["commit"]
        parse_lock(_lock_data(steps={_REF: entry}))


@pytest.mark.parametrize(
    "version",
    ["2.4", "2.4.1.1", "v2.4.1", "02.4.1", "2.04.1", "2.4.01", "2.4.1-rc1", 2, None],
)
def test_parse_lock_rejects_malformed_versions(version: object) -> None:
    with pytest.raises(LockError, match=r"version: must be MAJOR.MINOR.PATCH"):
        parse_lock(_lock_data(steps={_REF: _entry(version=version)}))


def test_parse_lock_version_major_must_match_the_reference() -> None:
    with pytest.raises(LockError) as excinfo:
        parse_lock(_lock_data(steps={_REF: _entry(version="3.1.0")}))
    assert "version" in str(excinfo.value)
    assert "major 3" in str(excinfo.value)


@pytest.mark.parametrize(
    "commit",
    ["AB" * 20, "ab" * 19, "ab" * 21, "zz" * 20, 42, None],
)
def test_parse_lock_rejects_malformed_commits(commit: object) -> None:
    with pytest.raises(LockError, match=r"commit: must be 40 lowercase hex"):
        parse_lock(_lock_data(steps={_REF: _entry(commit=commit)}))


@pytest.mark.parametrize(
    "content_hash",
    [
        "cd" * 32,
        "md5:" + "cd" * 32,
        "sha256:" + "cd" * 31,
        "sha256:" + "cd" * 33,
        "sha256:" + "CD" * 32,
        "",
        None,
    ],
)
def test_parse_lock_rejects_malformed_content_hashes(content_hash: object) -> None:
    with pytest.raises(LockError, match=r"content_hash: must be 'sha256:'"):
        parse_lock(_lock_data(steps={_REF: _entry(content_hash=content_hash)}))


@pytest.mark.parametrize(
    "repository",
    ["", "   ", "https://github.com/ac me/x.git", "a\\b", 1, None],
)
def test_parse_lock_rejects_malformed_repositories(repository: object) -> None:
    with pytest.raises(LockError, match=r"repository:"):
        parse_lock(_lock_data(steps={_REF: _entry(repository=repository)}))


def test_parse_lock_accepts_a_content_hash_from_contenthash(tmp_path: Path) -> None:
    step_dir = tmp_path / "eval" / "score"
    step_dir.mkdir(parents=True)
    (step_dir / "step.yaml").write_text("image: alpine\n", encoding="utf-8")
    content_hash = step_content_hash(tmp_path, "eval/score")
    lock = parse_lock(_lock_data(steps={_REF: _entry(content_hash=content_hash)}))
    assert lock.steps[_REF].content_hash == content_hash


# ---------------------------------------------------------------------------
# entry_for
# ---------------------------------------------------------------------------


def test_entry_for() -> None:
    lock = _lock()
    assert lock.entry_for(_REF) == LockEntry(
        version=_VERSION,
        commit=_COMMIT,
        content_hash=_CONTENT_HASH,
        repository=_REPOSITORY,
    )


def test_entry_for_missing_reference() -> None:
    with pytest.raises(KeyError, match=_OTHER_REF):
        _lock().entry_for(_OTHER_REF)


def test_entry_for_validates_the_reference() -> None:
    with pytest.raises(LockError, match="major:"):
        _lock().entry_for("acme:eval/score@02")


# ---------------------------------------------------------------------------
# dump_lock
# ---------------------------------------------------------------------------


def test_dump_lock_orders_stably() -> None:
    lock = _lock(
        {
            _OTHER_REF: LockEntry(
                version="1.2.0",
                commit=_COMMIT,
                content_hash=_CONTENT_HASH,
                repository=_REPOSITORY,
            ),
            _REF: LockEntry(
                version=_VERSION,
                commit=_COMMIT,
                content_hash=_CONTENT_HASH,
                repository=_REPOSITORY,
            ),
        }
    )
    text = dump_lock(lock)
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines[0] == "version: 1"
    assert lines[1] == "steps:"
    assert lines[2].startswith(f"  {_OTHER_REF}: {{version: 1.2.0, ")
    assert lines[3].startswith(f"  {_REF}: {{version: {_VERSION}, ")
    # The dumped document round-trips through parse_lock unchanged.
    assert parse_lock(yaml.safe_load(text)) == lock


def test_dump_lock_is_deterministic() -> None:
    lock = _lock()
    assert dump_lock(lock) == dump_lock(lock)
    again = parse_lock(yaml.safe_load(dump_lock(lock)))
    assert dump_lock(again) == dump_lock(lock)


def test_dump_lock_validates_the_lock() -> None:
    bad = LockFile(
        version=1,
        steps={
            _REF: LockEntry(
                version=_VERSION,
                commit="not-a-commit",
                content_hash=_CONTENT_HASH,
                repository=_REPOSITORY,
            )
        },
    )
    with pytest.raises(LockError, match=r"commit: must be 40 lowercase hex"):
        dump_lock(bad)
    with pytest.raises(LockError, match=r"version: must be 1"):
        dump_lock(LockFile(version=2, steps={}))


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def test_update_replaces_an_entry() -> None:
    lock = _lock()
    hit = _hit(version="2.5.0", commit="cd" * 20)
    updated = update(lock, [hit])
    assert updated is not lock
    assert updated.entry_for(_REF) == LockEntry(
        version="2.5.0",
        commit="cd" * 20,
        content_hash=_CONTENT_HASH,
        repository=_REPOSITORY,
    )
    # The input lock is not modified.
    assert lock.entry_for(_REF).version == _VERSION


def test_update_keeps_unhit_entries_and_adds_new_ones() -> None:
    lock = _lock()
    hit = _hit(ref=_OTHER_REF, version="1.2.0")
    updated = update(lock, [hit])
    assert updated.entry_for(_REF) == lock.entry_for(_REF)
    assert updated.entry_for(_OTHER_REF).version == "1.2.0"


def test_update_without_hits_returns_an_equal_lock() -> None:
    lock = _lock()
    assert update(lock, []) == lock
    assert update(lock, []) is not lock


def test_update_accepts_identical_duplicate_hits() -> None:
    updated = update(_lock(), [_hit(), _hit()])
    assert updated.entry_for(_REF).version == _VERSION


def test_update_rejects_conflicting_duplicate_hits() -> None:
    with pytest.raises(LockError, match="hit twice with different values"):
        update(_lock(), [_hit(version="2.5.0"), _hit(version="2.4.1")])


def test_update_rejects_non_hit_values() -> None:
    with pytest.raises(LockError, match=r"hits\[0\]: expected a LockHit"):
        update(_lock(), [{"ref": _REF}])  # type: ignore[list-item]


@pytest.mark.parametrize(
    "field, value, message",
    [
        ("ref", "acme:eval/score@02", "major:"),
        ("ref", "eval/score@2", "ref:"),
        ("version", "2.4", "version: must be MAJOR.MINOR.PATCH"),
        ("version", "3.1.0", "differs from the reference major"),
        ("commit", "short", "commit: must be 40 lowercase hex"),
        ("content_hash", "sha256:xx", "content_hash:"),
        ("repository", "a b", "repository:"),
    ],
)
def test_update_rejects_malformed_hits(
    field: str, value: object, message: str
) -> None:
    with pytest.raises(LockError, match=message):
        update(_lock(), [_hit(**{field: value})])


def test_update_validates_the_input_lock() -> None:
    bad = LockFile(
        version=1,
        steps={
            _REF: LockEntry(
                version=_VERSION,
                commit=_COMMIT,
                content_hash="not-a-hash",
                repository=_REPOSITORY,
            )
        },
    )
    with pytest.raises(LockError, match="content_hash:"):
        update(bad, [])
