# SPDX-License-Identifier: Apache-2.0

"""Release toy channels and step repos into local git repos, signed with
test keys.

A channel repo carries a signed ``channel.yaml`` and the keys it vouches
for; a step repo carries, per released version, an annotated tag and the
signed release record at the tip: the layout the channel cache reads.
Nothing here touches the network.
"""

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml

from gbcommon.catalogue.channel import load_channel_index, sign_channel_index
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


def new_keypair(directory: Path, stem: str = "test") -> tuple[Path, Path]:
    """Write a fresh key pair ``<stem>.key`` / ``<stem>.pub``; return the paths."""
    private, public = directory / f"{stem}.key", directory / f"{stem}.pub"
    generate_keypair(private, public)
    return private, public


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
