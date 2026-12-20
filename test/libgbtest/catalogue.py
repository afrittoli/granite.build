# SPDX-License-Identifier: Apache-2.0

"""Release a toy catalogue into a local bare git repo, signed with a test key.

The release record and its signature are published to a separate bare repo
that holds only records, as a ``git`` record source would serve them.  Used
by the catalogue resolution tests; nothing here touches the network.
"""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import yaml

from gbcommon.catalogue.approval import build_approval
from gbcommon.catalogue.channel import load_channel_index, sign_channel_index
from gbcommon.catalogue.distribution import (
    APPROVAL_MEDIA_TYPE,
    RECORD_MEDIA_TYPE,
    HttpAccess,
    build_oci_layout,
    build_wheel,
    push_oci,
    push_referrer,
)
from gbcommon.catalogue.release import ReleaseRecord, build_release_record
from gbcommon.catalogue.signing import (
    generate_keypair,
    public_key_fingerprint,
    sign_blob,
)
from gbcommon.catalogue.steprelease import (
    build_step_release_record,
    tag_for,
)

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
        source: The canonical source the record names (empty for a v1
            record).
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
    source: str = ""

    def entry(self, name: str) -> dict:
        """A space.yaml ``catalogues:`` entry pinning this release.

        The entry carries the record's ``catalogue`` name: the release must
        be a release of that catalogue whatever local ``name`` keys it.
        """
        return {
            "name": name,
            "uri": self.uri,
            "version": self.version,
            "commit": self.commit,
            "catalogue": catalogue_name(self),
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
    record_source: Optional[str] = None,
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
        record_source: The ``--source`` of the release; None names the bare
            repo (``git+file://<bare>``, stored canonical), empty writes a
            v1 record without a source.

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
    bare = tmp / f"{label}.git"
    if record_source is None:
        record_source = f"git+file://{bare}"
    built = build_release_record(pristine, commit, source=record_source)
    record = built.to_canonical_json()
    private, public = key or new_keypair(tmp, key_stem)
    signature = sign_blob(record, private.read_bytes()) if sign else ""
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
        source=built.source,
    )


def approve_release(
    released: ReleasedCatalogue,
    key: "Path | tuple[Path, Path]",
    approvals_bare: Path,
    path: str = "",
    approved_by: str = "security",
) -> bytes:
    """Sign an approval of ``released`` and publish it to a bare git repo.

    The approval goes to ``<path>/<catalogue>/<version>.json`` and ``.sig`` at
    the tip of ``main`` in ``approvals_bare``, which is created when missing
    (the layout of a ``git`` approval source).

    Args:
        released: The release to approve.
        key: The approver's private key file, or a ``(private, public)`` pair.
        approvals_bare: The approvals repo (a bare git repo).
        path: The directory holding the approvals inside the repo.
        approved_by: Written as the approval's ``approved_by``.

    Returns:
        The signed approval bytes.
    """
    private = key[0] if isinstance(key, tuple) else key
    approval = build_approval(released.record_json, approved_by)
    data = approval.to_canonical_json()
    signature = sign_blob(data, Path(private).read_bytes())
    approvals_bare = Path(approvals_bare)
    if not approvals_bare.exists():
        git(
            approvals_bare.parent,
            "init",
            "-q",
            "--bare",
            "-b",
            "main",
            str(approvals_bare),
        )
    work = Path(tempfile.mkdtemp(prefix="approvals-", dir=approvals_bare.parent))
    try:
        git(work, "init", "-q", "-b", "main")
        git(work, "remote", "add", "origin", str(approvals_bare))
        if git(approvals_bare, "for-each-ref", "refs/heads/main"):
            git(work, "fetch", "-q", "origin", "main")
            git(work, "reset", "-q", "--hard", "FETCH_HEAD")
        prefix = work / path.strip("/") if path.strip("/") else work
        target = prefix / approval.catalogue / f"{approval.version}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.with_suffix(".sig").write_text(signature + "\n", encoding="ascii")
        git(work, "add", "-A")
        git(
            work,
            "commit",
            "-q",
            "-m",
            f"approve {approval.catalogue} {approval.version}",
        )
        git(work, "push", "-q", "origin", "HEAD:main")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return data


def git_approval_source(
    released: ReleasedCatalogue, approvals_bare: Path, path: str = ""
) -> dict:
    """The ``catalogue_record_sources`` entry of ``released`` with a git
    approval source that reads ``approvals_bare``."""
    entry = git_record_source(released)
    entry["approval_sources"] = [
        {"kind": "git", "uri": f"git+file://{approvals_bare}", "path": path}
    ]
    return entry


def catalogue_name(released: ReleasedCatalogue) -> str:
    """The ``catalogue`` of the release record (not a space's local name)."""
    return json.loads(released.record_json)["catalogue"]


def publish_release_pypi(
    released: ReleasedCatalogue,
    wheels_dir: Path,
    tree: Optional[Path] = None,
    record_json: Optional[bytes] = None,
    signature: Optional[str] = None,
) -> tuple[Path, str]:
    """Build the release's wheel into ``wheels_dir`` (a PyPIServer root).

    Args:
        released: The release.
        wheels_dir: The directory the index serves.
        tree: The tree to package (``released.pristine`` by default; another
            one makes a tampered wheel).
        record_json: The record to carry (the release's by default).
        signature: Its signature (the release's by default).

    Returns:
        The wheel and its ``sha256:<hex>`` digest.
    """
    wheel = build_wheel(
        tree or released.pristine,
        released.record_json if record_json is None else record_json,
        released.signature if signature is None else signature,
        Path(wheels_dir),
    )
    return wheel, "sha256:" + hashlib.sha256(wheel.read_bytes()).hexdigest()


def pypi_entry(
    released: ReleasedCatalogue,
    name: str,
    simple_url: str,
    digest: str,
    package: str = "",
) -> dict:
    """A space.yaml ``catalogues:`` entry pinning the release's wheel.

    ``simple_url`` is an ``http(s)://`` simple index URL; the pin uses
    ``pypi+http(s)://``.
    """
    package = package or f"gb-catalogue-{catalogue_name(released)}"
    return {
        "name": name,
        "uri": f"pypi+{simple_url.rstrip('/')}/{package}=={released.version}",
        "version": released.version,
        "commit": released.commit,
        "digest": digest,
        "catalogue": catalogue_name(released),
    }


def publish_release_oci(
    released: ReleasedCatalogue,
    registry: str,
    repository: str,
    tmp: Path,
    *,
    tree_only: bool = False,
    release_referrer: Optional[bool] = None,
    tag: Optional[str] = None,
    tree: Optional[Path] = None,
    record_json: Optional[bytes] = None,
    signature: Optional[str] = None,
    access: Optional[HttpAccess] = None,
) -> str:
    """Push the release as an OCI artifact; return its manifest digest.

    Args:
        released: The release.
        registry: The registry base URL (a local or fake one only).
        repository: The repository path.
        tmp: A scratch directory for the OCI layout.
        tree_only: Push the tree layer alone.
        release_referrer: Also push the record and signature as a release
            referrer of the artifact; by default only for ``tree_only``.
        tag: The tag (the version by default).
        tree: The tree to package (``released.pristine`` by default).
        record_json: The record to carry (the release's by default).
        signature: Its signature (the release's by default).
        access: Credentials for the registry.
    """
    record = released.record_json if record_json is None else record_json
    sig = released.signature if signature is None else signature
    layout = Path(tempfile.mkdtemp(prefix="oci-layout-", dir=tmp))
    build_oci_layout(
        tree or released.pristine, record, sig, layout, tree_only=tree_only
    )
    digest = push_oci(
        layout, registry, repository, tag or released.version, access=access
    )
    if release_referrer if release_referrer is not None else tree_only:
        push_referrer(
            registry,
            repository,
            digest,
            RECORD_MEDIA_TYPE,
            record,
            RECORD_MEDIA_TYPE,
            sig,
            access=access,
        )
    return digest


def oci_entry(
    released: ReleasedCatalogue, name: str, registry: str, repository: str, digest: str
) -> dict:
    """A space.yaml ``catalogues:`` entry pinning an OCI artifact by digest.

    ``registry`` is the registry base URL; the pin uses ``oci://<host:port>``.
    """
    netloc = registry.split("://", 1)[1].rstrip("/")
    return {
        "name": name,
        "uri": f"oci://{netloc}/{repository}@{digest}",
        "version": released.version,
        "commit": released.commit,
        "catalogue": catalogue_name(released),
    }


def push_approval_referrer(
    released: ReleasedCatalogue,
    key: "Path | tuple[Path, Path]",
    registry: str,
    repository: str,
    subject_digest: str,
    approved_by: str = "security",
    access: Optional[HttpAccess] = None,
) -> str:
    """Sign an approval of ``released`` and push it as a referrer of
    ``subject_digest``; return the referrer's digest."""
    private = key[0] if isinstance(key, tuple) else key
    data = build_approval(released.record_json, approved_by).to_canonical_json()
    signature = sign_blob(data, Path(private).read_bytes())
    return push_referrer(
        registry,
        repository,
        subject_digest,
        APPROVAL_MEDIA_TYPE,
        data,
        APPROVAL_MEDIA_TYPE,
        signature,
        access=access,
    )


def release_catalogue_versions(
    tmp: Path,
    versions: "list[str]",
    source: "str | Path" = "acme-eval-steps",
    key_stem: str = "test",
    edit: Optional[Callable[[Path, str], None]] = None,
    keys: Optional[dict] = None,
    record_source: Optional[str] = None,
) -> "dict[str, ReleasedCatalogue]":
    """Release several versions of one catalogue into one bare repo.

    Each version is one commit on ``main`` of the same bare repo, in the
    order given; its record and signature go to one records repo as
    ``<version>.json`` / ``<version>.sig``.  Each version's tree differs: the
    toy-accuracy score script carries a line naming the version.

    Args:
        tmp: A scratch directory.
        versions: The versions to release, oldest first.
        source: A demo repo name under ``demo/catalogue/repos``, or a directory.
        key_stem: Name of the default key pair files in ``tmp``.
        edit: Called as ``edit(tree, version)`` before each version is
            committed, to change that version's tree.
        keys: Version to the ``(private, public)`` pair that signs it; other
            versions are signed with the default key.
        record_source: The ``--source`` of every release; None names the
            bare repo, empty writes v1 records.

    Returns:
        Version to its release; all share ``bare``, ``uri``, ``records``.
    """
    source_dir = Path(source) if isinstance(source, Path) else DEMO_REPOS / source
    label = f"{source_dir.name}-multi-{key_stem}"
    work = tmp / f"{label}-work"
    shutil.copytree(source_dir, work)
    git(work, "init", "-q", "-b", "main")
    default_key = new_keypair(tmp, key_stem)
    keys = keys or {}
    records_work = tmp / f"{label}-records-src"
    records_work.mkdir()
    git(records_work, "init", "-q", "-b", "main")
    bare = tmp / f"{label}.git"
    if record_source is None:
        record_source = f"git+file://{bare}"
    built = []
    for version in versions:
        _set_version(work / "catalogue.yaml", version)
        score = work / "eval/toy-accuracy/bash/bash_scripts/toy-accuracy/score.py"
        if score.is_file():
            score.write_text(score.read_text() + f"\n# release {version}\n")
        if edit:
            edit(work, version)
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", f"release {version}")
        commit = git(work, "rev-parse", "HEAD")
        pristine = tmp / f"{label}-{version}-pristine"
        shutil.copytree(work, pristine, ignore=shutil.ignore_patterns(".git"))
        release_record = build_release_record(pristine, commit, source=record_source)
        record = release_record.to_canonical_json()
        private, public = keys.get(version) or default_key
        signature = sign_blob(record, private.read_bytes())
        (records_work / f"{version}.json").write_bytes(record)
        (records_work / f"{version}.sig").write_text(signature, encoding="utf-8")
        built.append((version, commit, private, public, pristine, record, signature))
    git(records_work, "add", "-A")
    git(records_work, "commit", "-q", "-m", "release records")
    git(tmp, "clone", "-q", "--bare", str(work), str(bare))
    records = tmp / f"{label}-records.git"
    git(tmp, "clone", "-q", "--bare", str(records_work), str(records))
    return {
        version: ReleasedCatalogue(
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
            source=ReleaseRecord.from_json(record).source,
        )
        for version, commit, private, public, pristine, record, signature in built
    }


# ── channels: a signed channel index and the step repos it distributes ────────


def step_definition(step: str, version: str) -> dict:
    """A minimal, valid definition of ``step`` at ``version``."""
    return {
        "name": step,
        "major": int(version.split(".")[0]),
        "version": version,
        "description": f"The {step} test step.",
        "config": {"type": "object", "additionalProperties": False, "properties": {}},
    }


def _write_yaml(path: Path, data) -> None:
    """Write ``data`` to ``path`` as YAML, creating parent directories."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


@dataclass
class ReleasedStep:
    """A step released from a git repo, tagged and signed per version.

    The repo carries, per released version, an annotated ``<step>/v<version>``
    tag on the release commit and the signed release record at
    ``<step>/<version>.json`` / ``.sig`` at the tip: the layout the channel
    cache reads.  Its uri is the working repo itself, so a later commit (a
    new release) is visible to a fetch without a push.
    """

    step: str
    work: Path
    uri: str
    versions: list
    private_key: Path
    public_key: Path

    def repository_entry(self, **spec) -> dict:
        """The channel.yaml ``repositories`` entry distributing this step."""
        entry = {
            "uri": self.uri,
            "signer": public_key_fingerprint(self.public_key.read_bytes()),
        }
        entry.update(spec)
        return entry

    def release(self, version: str) -> str:
        """Release ``version``: commit its definition, tag it, record it."""
        _write_yaml(
            self.work / self.step / "definition.yaml",
            step_definition(self.step, version),
        )
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", f"release {self.step} {version}")
        commit = git(self.work, "rev-parse", "HEAD")
        git(
            self.work,
            "tag",
            "-a",
            tag_for(self.step, version),
            "-m",
            f"{self.step} {version}",
        )
        record = build_step_release_record(
            self.work, self.step, commit, source=self.uri
        )
        record_json = record.to_canonical_json()
        signature = sign_blob(record_json, self.private_key.read_bytes())
        (self.work / self.step / f"{version}.json").write_bytes(record_json)
        (self.work / self.step / f"{version}.sig").write_text(
            signature, encoding="utf-8"
        )
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", f"release record {version}")
        self.versions.append(version)
        return commit


def release_step(
    tmp: Path, step: str = "eval/score", versions=(), key_stem: str = ""
) -> ReleasedStep:
    """A step repo with ``versions`` released (see :class:`ReleasedStep`)."""
    stem = key_stem or step.replace("/", "-")
    private, public = new_keypair(tmp, stem)
    work = tmp / f"{stem}-repo"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    released = ReleasedStep(
        step=step,
        work=work,
        uri=f"git+file://{work}",
        versions=[],
        private_key=private,
        public_key=public,
    )
    for version in versions:
        released.release(version)
    return released


@dataclass
class ReleasedChannel:
    """A channel repo: a signed ``channel.yaml`` and the keys it vouches for.

    The repo carries every key it vouches for as ``keys/<fingerprint>.pem``:
    its own signer and each repository's step release signer.  Its uri is
    the working repo itself, so a published index is visible to a fetch
    without a push.
    """

    name: str
    work: Path
    uri: str
    private_key: Path
    public_key: Path

    @property
    def fingerprint(self) -> str:
        """The fingerprint of the channel's own signing key."""
        return public_key_fingerprint(self.public_key.read_bytes())

    def publish(
        self,
        index: dict,
        keys: Optional[dict] = None,
        sign: bool = True,
        signature: str = "",
    ) -> str:
        """Write, sign and commit a new channel index; return its commit.

        ``keys`` maps fingerprints to public key files, copied into the
        repo's ``keys/`` directory (the channel's own key is always carried).
        With ``sign`` false, or a ``signature`` given, the signature written
        is that instead of a fresh one (a wrong one, for tamper tests).
        """
        _write_yaml(self.work / "channel.yaml", index)
        keys_dir = self.work / "keys"
        keys_dir.mkdir(exist_ok=True)
        carried = {self.fingerprint: self.public_key}
        carried.update(keys or {})
        for fingerprint, path in carried.items():
            (keys_dir / f"{fingerprint}.pem").write_bytes(Path(path).read_bytes())
        if signature:
            written = signature
        elif sign:
            written = sign_channel_index(
                load_channel_index(self.work), self.private_key.read_bytes()
            )
        else:
            written = ""
        (self.work / "channel.yaml.sig").write_text(written + "\n", encoding="ascii")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-q", "-m", "channel index")
        return git(self.work, "rev-parse", "HEAD")

    def index(self, repositories: list) -> dict:
        """A channel.yaml mapping distributing ``repositories``."""
        return {"channel": self.name, "repositories": repositories}


def release_channel(
    tmp: Path, name: str = "acme", key_stem: str = "channel"
) -> ReleasedChannel:
    """An empty channel repo, ready to publish indexes."""
    private, public = new_keypair(tmp, key_stem)
    work = tmp / f"{name}-channel"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    return ReleasedChannel(
        name=name,
        work=work,
        uri=f"git+file://{work}",
        private_key=private,
        public_key=public,
    )
