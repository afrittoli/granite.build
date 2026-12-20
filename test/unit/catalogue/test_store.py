#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Unit tests for :mod:`gbserver.catalogue.store`'s records-repo reading."""

from pathlib import Path

import pytest
from libgbtest.catalogue import git

from gbserver.catalogue.store import list_git_records

pytestmark = pytest.mark.standalone


def test_list_git_records_lists_signed_versions_in_order(tmp_path: Path) -> None:
    """Only root-level versioned names with a ``.sig`` count, sorted ascending."""
    work = tmp_path / "records-src"
    work.mkdir()
    for version in ("2.10.0", "0.2.1", "1.0.0"):
        (work / f"{version}.json").write_text("{}", encoding="utf-8")
        (work / f"{version}.sig").write_text("sig", encoding="utf-8")
    # A record without a signature, a non-version name and a nested record
    # never count.
    (work / "1.1.0.json").write_text("{}", encoding="utf-8")
    (work / "notes.txt").write_text("", encoding="utf-8")
    nested = work / "nested"
    nested.mkdir()
    (nested / "3.0.0.json").write_text("{}", encoding="utf-8")
    (nested / "3.0.0.sig").write_text("sig", encoding="utf-8")
    git(work, "init", "-q", "-b", "main")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "release records")
    bare = tmp_path / "records.git"
    git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))

    assert list_git_records(f"git+file://{bare}") == ["0.2.1", "1.0.0", "2.10.0"]
