# SPDX-License-Identifier: Apache-2.0

"""Offline ``gb catalogue`` commands.

These run without a gbserver: they are what a catalogue's CI (``check``,
``diff``) and its release job (``keygen``, ``release``, ``verify``) run.  The
gbcommon.catalogue imports are deliberately inside the command functions so
they never add to ``gb``'s startup cost.
"""

import re
import sys
from pathlib import Path
from typing import NoReturn

import click

_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


def _fail(message: str) -> NoReturn:
    """Print a one-line error to stderr and exit 1."""
    click.echo(f"error: {' '.join(str(message).split())}", err=True)
    sys.exit(1)


@click.group("catalogue")
def cli():
    """Offline catalogue commands for CI and release jobs."""


@cli.command()
@click.argument("root", type=click.Path(file_okay=False))
def check(root):
    """Parse every step definition in a catalogue tree."""
    from gbcommon.catalogue.release import ReleaseError, discover_steps

    try:
        steps = discover_steps(Path(root))
    except ReleaseError as exc:
        _fail(str(exc))
    for step_dir, definition in steps:
        click.echo(f"ok {definition.ref}  {step_dir}")


@cli.command()
@click.argument("old", type=click.Path(dir_okay=False))
@click.argument("new", type=click.Path(dir_okay=False))
def diff(old, new):
    """Diff two step definitions and classify the contract change."""
    from gbcommon.catalogue import contractdiff

    code = contractdiff.main([old, new])
    # contractdiff prints with plain print(), so flush its buffered output
    # before exiting: an unflushed block-buffered stderr would be lost.
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(code)


@cli.command()
@click.option(
    "--private",
    required=True,
    type=click.Path(dir_okay=False),
    help="Path to write the private key PEM to.",
)
@click.option(
    "--public",
    required=True,
    type=click.Path(dir_okay=False),
    help="Path to write the public key PEM to.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Overwrite existing key files.",
)
def keygen(private, public, force):
    """Generate an ECDSA P-256 release signing key pair."""
    from gbcommon.catalogue.signing import generate_keypair

    for path in (private, public):
        if Path(path).exists() and not force:
            _fail(f"{path} already exists; use --force to overwrite")
    try:
        generate_keypair(Path(private), Path(public))
    except OSError as exc:
        _fail(f"cannot write key files: {exc}")
    click.echo(f"wrote {private}")
    click.echo(f"wrote {public}")


@cli.command()
@click.argument("root", type=click.Path(file_okay=False))
@click.option(
    "--commit",
    required=True,
    help="The 40 hex character git commit being released.",
)
@click.option(
    "--key",
    required=True,
    type=click.Path(dir_okay=False),
    help="The PEM private key to sign the record with.",
)
@click.option(
    "--out",
    required=True,
    type=click.Path(file_okay=False),
    help="Directory to write the release record and signature into.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Overwrite an existing record for the same version.",
)
def release(root, commit, key, out, force):
    """Build and sign a release record for a catalogue tree."""
    from gbcommon.catalogue.release import ReleaseError, build_release_record
    from gbcommon.catalogue.signing import SignatureError, sign_blob

    if not _COMMIT_RE.fullmatch(commit):
        _fail("--commit must be 40 lowercase hex characters")
    try:
        record = build_release_record(Path(root), commit)
        private_pem = Path(key).read_bytes()
    except ReleaseError as exc:
        _fail(str(exc))
    except OSError as exc:
        _fail(f"cannot read private key: {exc}")
    record_path = Path(out) / f"{record.catalogue}-{record.version}.json"
    signature_path = record_path.with_suffix(".sig")
    if record_path.exists() and not force:
        _fail(f"{record_path} already exists; use --force to overwrite")
    record_bytes = record.to_canonical_json()
    try:
        signature = sign_blob(record_bytes, private_pem)
    except SignatureError as exc:
        _fail(str(exc))
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.write_bytes(record_bytes)
    signature_path.write_text(signature + "\n", encoding="ascii")
    click.echo(str(record_path))
    click.echo(f"{len(record.steps)} steps")
    for step in record.steps:
        click.echo(f"{step.name}@{step.major} {step.content_hash}")


@cli.command()
@click.argument("root", type=click.Path(file_okay=False))
@click.option(
    "--record",
    required=True,
    type=click.Path(dir_okay=False),
    help="The release record JSON file to verify.",
)
@click.option(
    "--signature",
    required=True,
    type=click.Path(dir_okay=False),
    help="The base64 signature file for the record.",
)
@click.option(
    "--trust",
    "trusts",
    multiple=True,
    required=True,
    metavar="NAME=PUBLIC_PEM",
    help="A trusted signer as NAME=PUBLIC_PEM; repeat for more than one.",
)
@click.option(
    "--step",
    "steps",
    multiple=True,
    metavar="REF",
    help="Verify only this step as name@major; repeat for more than one.",
)
def verify(root, record, signature, trusts, steps):
    """Verify a signed release record against a catalogue tree."""
    from gbcommon.catalogue.release import (
        ReleaseError,
        ReleaseRecord,
        verify_tree,
    )
    from gbcommon.catalogue.signing import (
        SignatureError,
        TrustedSigner,
        verify_release,
    )

    signers = []
    for entry in trusts:
        name, sep, pem_path = entry.partition("=")
        if not sep or not name or not pem_path:
            _fail(f"--trust must be NAME=PUBLIC_PEM: {entry!r}")
        try:
            public_pem = Path(pem_path).read_bytes()
        except OSError as exc:
            _fail(f"cannot read public key {pem_path}: {exc}")
        signers.append(TrustedSigner(name=name, public_key_pem=public_pem))
    wanted = []
    for ref in steps:
        name, sep, major = ref.rpartition("@")
        if not sep or not name or not major.isdigit() or int(major) < 1:
            _fail(f"--step must be name@major: {ref!r}")
        wanted.append((name, int(major)))
    try:
        record_bytes = Path(record).read_bytes()
        signature_b64 = Path(signature).read_bytes()
    except OSError as exc:
        _fail(f"cannot read release record or signature: {exc}")
    try:
        signer = verify_release(record_bytes, signature_b64, signers)
        parsed = ReleaseRecord.from_json(record_bytes)
        verify_tree(Path(root), parsed, wanted or None)
    except (SignatureError, ReleaseError) as exc:
        _fail(str(exc))
    count = len(wanted) if wanted else len(parsed.steps)
    click.echo(
        f"verified {parsed.catalogue} {parsed.version} ({parsed.commit}) "
        f"signed by {signer}; {count} steps match"
    )
