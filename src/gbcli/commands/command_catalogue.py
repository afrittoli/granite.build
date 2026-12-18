# SPDX-License-Identifier: Apache-2.0

"""Offline ``gb catalogue`` commands.

These run without a gbserver: they are what a catalogue's CI (``check``,
``diff``) and its release job (``keygen``, ``release``, ``verify``,
``package``, ``publish-pypi``, ``push-oci``, ``mirror``, ``fetch``) run.  The
gbcommon.catalogue imports are deliberately inside the command functions so
they never add to ``gb``'s startup cost.
"""

import re
import sys
from pathlib import Path
from typing import NoReturn

import click

_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")


def _fail(message: str) -> NoReturn:
    """Print a one-line error to stderr and exit 1."""
    click.echo(f"error: {' '.join(str(message).split())}", err=True)
    sys.exit(1)


def _trusted_signers(trusts: tuple[str, ...]) -> list:
    """Build the trusted signers named by repeated ``--trust`` options.

    Args:
        trusts: ``NAME=PUBLIC_PEM`` entries.

    Returns:
        The signers, in the order given.

    Exits with a one-line error when an entry is malformed or its public
    key cannot be read.
    """
    from gbcommon.catalogue.signing import TrustedSigner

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
    return signers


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
    from gbcommon.catalogue.signing import SignatureError, verify_release

    signers = _trusted_signers(trusts)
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


@cli.command()
@click.argument("root", type=click.Path(file_okay=False))
@click.option(
    "--record",
    required=True,
    type=click.Path(dir_okay=False),
    help="The release record JSON file for the tree.",
)
@click.option(
    "--signature",
    required=True,
    type=click.Path(dir_okay=False),
    help="The base64 signature file for the record.",
)
@click.option(
    "--out",
    required=True,
    type=click.Path(file_okay=False),
    help="Directory to write the wheel and/or OCI layout into.",
)
@click.option(
    "--wheel/--no-wheel",
    default=True,
    help="Build a wheel carrying the tree and its release record.",
)
@click.option(
    "--oci/--no-oci",
    default=True,
    help="Build an OCI image layout carrying the tree and its release record.",
)
def package(root, record, signature, out, wheel, oci):
    """Build release artifacts (wheel, OCI layout) from a catalogue tree."""
    from gbcommon.catalogue.distribution import (
        DistributionError,
        build_oci_layout,
        build_wheel,
    )
    from gbcommon.catalogue.release import ReleaseError, ReleaseRecord, verify_tree

    if not wheel and not oci:
        _fail("nothing to build: pass --wheel and/or --oci")
    try:
        record_bytes = Path(record).read_bytes()
        signature_bytes = Path(signature).read_bytes()
    except OSError as exc:
        _fail(f"cannot read release record or signature: {exc}")
    if not signature_bytes.strip():
        _fail(f"signature file is empty: {signature}")
    try:
        signature_b64 = signature_bytes.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        _fail(f"signature file is not valid text: {exc}")
    try:
        parsed = ReleaseRecord.from_json(record_bytes)
        verify_tree(Path(root), parsed)
        wheel_path = layout_path = None
        if wheel:
            wheel_path = build_wheel(Path(root), record_bytes, signature_b64, Path(out))
        if oci:
            layout_path = build_oci_layout(
                Path(root), record_bytes, signature_b64, Path(out)
            )
    except (DistributionError, ReleaseError, OSError) as exc:
        _fail(str(exc))
    if wheel_path is not None:
        click.echo(str(wheel_path))
    if layout_path is not None:
        click.echo(str(layout_path))


@cli.command("publish-pypi")
@click.argument("wheel", type=click.Path(dir_okay=False))
@click.option(
    "--upload-url",
    required=True,
    help="The index's upload endpoint URL.",
)
@click.option(
    "--username",
    required=True,
    help="Basic-auth user name for the upload.",
)
@click.option(
    "--password-env",
    required=True,
    metavar="VAR",
    help="Name of the environment variable holding the upload password.",
)
def publish_pypi(wheel, upload_url, username, password_env):
    """Upload a release wheel to a Python package index."""
    import os

    from gbcommon.catalogue.distribution import DistributionError, publish_wheel

    password = os.environ.get(password_env)
    if not password:
        _fail(f"--password-env names an unset or empty variable: {password_env}")
    try:
        publish_wheel(Path(wheel), upload_url, username, password)
    except (DistributionError, OSError) as exc:
        _fail(str(exc))
    click.echo(f"published {wheel} to {upload_url}")


@cli.command("push-oci")
@click.argument("layout", type=click.Path(file_okay=False))
@click.option(
    "--registry",
    required=True,
    help="The registry's base URL.",
)
@click.option(
    "--repository",
    required=True,
    help="The repository path, e.g. acme/eval-steps.",
)
@click.option(
    "--tag",
    required=True,
    help="The tag to create or update.",
)
def push_oci(layout, registry, repository, tag):
    """Push an OCI image layout to a registry."""
    from gbcommon.catalogue.distribution import (
        DistributionError,
    )
    from gbcommon.catalogue.distribution import push_oci as push

    try:
        digest = push(Path(layout), registry, repository, tag)
    except (DistributionError, OSError) as exc:
        _fail(str(exc))
    click.echo(f"pushed {registry}/{repository}:{tag}@{digest}")


@cli.command()
@click.option(
    "--from-registry",
    required=True,
    help="The source registry's base URL.",
)
@click.option(
    "--from-repository",
    required=True,
    help="The source repository path.",
)
@click.option(
    "--reference",
    required=True,
    help="The source tag or sha256 manifest digest.",
)
@click.option(
    "--to-registry",
    required=True,
    help="The destination registry's base URL.",
)
@click.option(
    "--to-repository",
    required=True,
    help="The destination repository path.",
)
@click.option(
    "--tag",
    required=True,
    help="The tag to create or update on the destination.",
)
def mirror(from_registry, from_repository, reference, to_registry, to_repository, tag):
    """Copy a catalogue artifact between OCI registries, unchanged."""
    from gbcommon.catalogue.distribution import DistributionError, copy_oci

    try:
        digest = copy_oci(
            from_registry, from_repository, reference, to_registry, to_repository, tag
        )
    except (DistributionError, OSError) as exc:
        _fail(str(exc))
    if _DIGEST_RE.fullmatch(reference) and digest != reference:
        _fail(f"mirrored digest {digest} differs from the source {reference}")
    click.echo(digest)


@cli.command()
@click.option(
    "--out",
    required=True,
    type=click.Path(file_okay=False),
    help="Directory to fetch and unpack the release into.",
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
    "--pypi",
    "pypi_url",
    metavar="SIMPLE_URL",
    help="Fetch through PyPI, from this PEP 503 simple index URL.",
)
@click.option(
    "--package",
    help="The distribution name to fetch via --pypi.",
)
@click.option(
    "--version",
    help="The exact version to fetch via --pypi.",
)
@click.option(
    "--oci-registry",
    help="Fetch through OCI, from this registry's base URL.",
)
@click.option(
    "--oci-repository",
    help="The repository path when fetching via --oci-registry.",
)
@click.option(
    "--reference",
    help="The tag or sha256 manifest digest when fetching via --oci-registry.",
)
def fetch(
    out,
    trusts,
    pypi_url,
    package,
    version,
    oci_registry,
    oci_repository,
    reference,
):
    """Fetch a catalogue release through one channel and verify it."""
    from gbcommon.catalogue.distribution import (
        DistributionError,
        fetch_wheel,
        pull_oci,
        unpack_wheel,
    )
    from gbcommon.catalogue.release import ReleaseError, ReleaseRecord, verify_tree
    from gbcommon.catalogue.signing import SignatureError, verify_release

    if bool(pypi_url) == bool(oci_registry):
        _fail("give exactly one channel: --pypi or --oci-registry")
    if pypi_url:
        channel = "pypi"
        if not package or not version:
            _fail("--pypi requires --package and --version")
    else:
        channel = "oci"
        if not oci_repository or not reference:
            _fail("--oci-registry requires --oci-repository and --reference")

    signers = _trusted_signers(trusts)
    out_dir = Path(out)
    try:
        if channel == "pypi":
            wheel = fetch_wheel(pypi_url, package, version, out_dir)
            bundle = unpack_wheel(wheel, out_dir)
        else:
            bundle = pull_oci(oci_registry, oci_repository, reference, out_dir)
        signer = verify_release(bundle.record_json, bundle.signature, signers)
        parsed = ReleaseRecord.from_json(bundle.record_json)
        verify_tree(bundle.tree, parsed)
    except (DistributionError, SignatureError, ReleaseError, OSError) as exc:
        _fail(str(exc))
    click.echo(
        f"verified {parsed.catalogue} {parsed.version} ({parsed.commit}) "
        f"signed by {signer} via {channel}; tree at {bundle.tree}"
    )
