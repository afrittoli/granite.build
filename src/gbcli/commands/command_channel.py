# SPDX-License-Identifier: Apache-2.0

"""Offline ``gb channel`` commands.

These run without a gbserver: they are what a channel maintainer runs.  The
gbcommon.catalogue imports are deliberately inside the command functions so
they never add to ``gb``'s startup cost.
"""

import sys
from pathlib import Path
from typing import NoReturn

import click


def _fail(message: str) -> NoReturn:
    """Print a one-line error to stderr and exit 1."""
    click.echo(f"error: {' '.join(str(message).split())}", err=True)
    sys.exit(1)


@click.group("channel")
def cli():
    """Offline channel index commands for channel maintainers."""


@cli.command()
@click.argument("directory", type=click.Path(file_okay=False))
def check(directory):
    """Parse and validate the channel.yaml at DIRECTORY."""
    from gbcommon.catalogue.channel import ChannelError, load_channel_index

    try:
        index = load_channel_index(Path(directory))
    except ChannelError as exc:
        _fail(str(exc))
    click.echo(f"channel {index.channel}")
    for repo in index.repositories:
        records = f" records {repo.records}" if repo.records else ""
        click.echo(f"repository {repo.uri} signer {repo.signer}{records}")
        for name in sorted(repo.steps):
            step = repo.steps[name]
            if step.range:
                listed = f"range {step.range}"
            else:
                listed = "versions " + ", ".join(step.versions)
            withdrawn = (
                f" (withdrawn: {', '.join(step.withdrawn)})" if step.withdrawn else ""
            )
            click.echo(f"  {name}: {listed}{withdrawn}")


@cli.command()
@click.argument("directory", type=click.Path(file_okay=False))
@click.option(
    "--key",
    required=True,
    type=click.Path(dir_okay=False),
    help="The PEM private key to sign the channel index with.",
)
def sign(directory, key):
    """Sign the channel.yaml at DIRECTORY, writing channel.yaml.sig next to it."""
    from gbcommon.catalogue.channel import (
        ChannelError,
        load_channel_index,
        sign_channel_index,
    )
    from gbcommon.catalogue.signing import SignatureError

    path = Path(directory)
    try:
        index = load_channel_index(path)
        private_pem = Path(key).read_bytes()
        signature = sign_channel_index(index, private_pem)
    except ChannelError as exc:
        _fail(str(exc))
    except OSError as exc:
        _fail(f"cannot read private key: {exc}")
    except SignatureError as exc:
        _fail(str(exc))
    signature_path = path / "channel.yaml.sig"
    try:
        signature_path.write_text(signature + "\n", encoding="ascii")
    except OSError as exc:
        _fail(f"cannot write {signature_path}: {exc}")
    click.echo(str(signature_path))


@cli.command()
@click.argument("directory", type=click.Path(file_okay=False))
@click.option(
    "--trust",
    "trust_file",
    required=True,
    type=click.Path(dir_okay=False),
    help="The PEM public key to verify the channel index signature with.",
)
def verify(directory, trust_file):
    """Verify the signature of the channel.yaml at DIRECTORY."""
    from gbcommon.catalogue.channel import (
        ChannelError,
        load_channel_index,
        verify_channel_index,
    )
    from gbcommon.catalogue.signing import SignatureError

    path = Path(directory)
    try:
        index = load_channel_index(path)
        signature = (path / "channel.yaml.sig").read_text(encoding="utf-8").strip()
        public_pem = Path(trust_file).read_bytes()
    except (ChannelError, OSError, UnicodeDecodeError) as exc:
        _fail(str(exc))
    if not signature:
        _fail(f"{path / 'channel.yaml.sig'} is empty")
    try:
        verify_channel_index(index, signature, public_pem)
    except SignatureError as exc:
        _fail(str(exc))
    click.echo(f"verified channel {index.channel}; {len(index.repositories)} repositories")
