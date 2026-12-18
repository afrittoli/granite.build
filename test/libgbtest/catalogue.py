# SPDX-License-Identifier: Apache-2.0

"""Release a toy catalogue into a local bare git repo, signed with a test key.

The release record and its signature are published to a separate bare repo
that holds only records, as a ``git`` record source would serve them.  Used
by the catalogue resolution tests; nothing here touches the network.
"""

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from gbcommon.catalogue.release import build_release_record
from gbcommon.catalogue.signing import generate_keypair, sign_blob

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_REPOS = REPO_ROOT / "demo" / "catalogue" / "repos"

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd: Path, *args: str) -> str:
    """Run git in ``cwd`` with a fixed identity; return its stdout."""
    done = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **_GIT_ENV},
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


@dataclass(frozen=True)
class ReleasedCatalogue:
    """A catalogue released into a bare repo.

    Attributes:
        bare: The bare repo directory.
        uri: Its ``git+file://`` URI.
        records: The bare repo holding the release records.
        records_uri: Its ``git+file://`` URI (a git record source for it).
        version: The released version.
        commit: The release commit (the one the record names).
        private_key: The signing key file.
        public_key: The matching public key file.
        pristine: The tree the record was built from (for packaging tests).
        record_json: The canonical JSON bytes that were signed.
        signature: The base64 signature over ``record_json``.
    """

    bare: Path
    uri: str
    records: Path
    records_uri: str
    version: str
    commit: str
    private_key: Path
    public_key: Path
    pristine: Path
    record_json: bytes
    signature: str

    def entry(self, name: str) -> dict:
        """A space.yaml ``catalogues:`` entry pinning this release."""
        return {
            "name": name,
            "uri": self.uri,
            "version": self.version,
            "commit": self.commit,
        }

    def record_sources(self) -> list:
        """The ``catalogue_record_sources`` settings entry for this release."""
        return git_record_source(self)


def git_record_source(released: ReleasedCatalogue, path: str = "") -> dict:
    """The ``catalogue_record_sources`` settings fragment of a git record source.

    The release's records are published to ``released.records``, a bare git
    repo that holds only ``<version>.json`` / ``<version>.sig`` files at the
    tip of its default branch.
    """
    return {
        "uri": released.uri,
        "sources": [
            {"kind": "git", "uri": released.records_uri, "path": path},
        ],
    }


def new_keypair(directory: Path, stem: str = "test") -> tuple[Path, Path]:
    """Write a fresh key pair ``<stem>.key`` / ``<stem>.pub``; return the paths."""
    private, public = directory / f"{stem}.key", directory / f"{stem}.pub"
    generate_keypair(private, public)
    return private, public


def _set_version(catalogue_yaml: Path, version: str) -> None:
    lines = catalogue_yaml.read_text(encoding="utf-8").splitlines()
    catalogue_yaml.write_text(
        "\n".join(
            f"version: {version}" if x.startswith("version:") else x for x in lines
        )
        + "\n",
        encoding="utf-8",
    )


def release_catalogue(
    tmp: Path,
    source: "str | Path" = "acme-eval-steps",
    version: str = "1.0.0",
    key_stem: str = "test",
    tamper: Optional[Callable[[Path], None]] = None,
    sign: bool = True,
    key: Optional[tuple[Path, Path]] = None,
) -> ReleasedCatalogue:
    """Release a catalogue: commit the tree, record it, sign, publish both.

    The catalogue goes to a bare git repo of its own; the record and its
    signature go to a separate bare repo that holds only records (the shape
    of a ``git`` record source), as ``<version>.json`` / ``<version>.sig`` at
    the tip of its default branch.

    Args:
        tmp: A scratch directory.
        source: A demo repo name under ``demo/catalogue/repos``, or a directory.
        version: Written into catalogue.yaml.
        key_stem: Name of the key pair files in ``tmp``.
        tamper: Edits the released tree but not the tree the record is built
            from, so the record does not match the commit it names.
        sign: Write a signature (else an empty one).
        key: An existing ``(private, public)`` pair to sign with.

    Returns:
        The released catalogue.
    """
    source_dir = Path(source) if isinstance(source, Path) else DEMO_REPOS / source
    label = f"{source_dir.name}-{version}-{key_stem}"
    pristine = tmp / f"{label}-pristine"
    work = tmp / f"{label}-work"
    shutil.copytree(source_dir, pristine)
    _set_version(pristine / "catalogue.yaml", version)
    shutil.copytree(pristine, work)
    if tamper:
        tamper(work)
    git(work, "init", "-q", "-b", "main")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "release commit")
    commit = git(work, "rev-parse", "HEAD")
    record = build_release_record(pristine, commit).to_canonical_json()
    private, public = key or new_keypair(tmp, key_stem)
    signature = sign_blob(record, private.read_bytes()) if sign else ""
    bare = tmp / f"{label}.git"
    git(tmp, "clone", "-q", "--bare", str(work), str(bare))
    records_work = tmp / f"{label}-records-src"
    records_work.mkdir()
    (records_work / f"{version}.json").write_bytes(record)
    (records_work / f"{version}.sig").write_text(signature, encoding="utf-8")
    git(records_work, "init", "-q", "-b", "main")
    git(records_work, "add", "-A")
    git(records_work, "commit", "-q", "-m", f"release record {version}")
    records = tmp / f"{label}-records.git"
    git(tmp, "clone", "-q", "--bare", str(records_work), str(records))
    return ReleasedCatalogue(
        bare=bare,
        uri=f"git+file://{bare}",
        records=records,
        records_uri=f"git+file://{records}",
        version=version,
        commit=commit,
        private_key=private,
        public_key=public,
        pristine=pristine,
        record_json=record,
        signature=signature,
    )
