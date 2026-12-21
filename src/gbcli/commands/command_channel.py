# SPDX-License-Identifier: Apache-2.0

"""``gb channel`` commands.

The ``check``, ``sign`` and ``verify`` commands run without a gbserver:
they are what a channel maintainer runs.  The ``refresh``, ``approve``,
``withdraw`` and ``status`` commands administer the server's channel cache
over its REST API.  The gbcommon.catalogue imports are deliberately inside
the command functions so they never add to ``gb``'s startup cost.
"""

import re
import sys
from pathlib import Path
from typing import NoReturn

import click

# A canonical MAJOR.MINOR.PATCH version: no leading zeros, so a typo'd
# spelling ("01.2.3") is refused here instead of tombstoning (or approving)
# a version key the channel never offered.
_VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def _fail(message: str) -> NoReturn:
    """Print a one-line error to stderr and exit 1."""
    click.echo(f"error: {' '.join(str(message).split())}", err=True)
    sys.exit(1)


def _call(action: str, call, token: str):
    """Run a channel admin call against the server, failing on its errors.

    Args:
        action: What the call does, for the error message.
        call: The ``gbcli.utils.gbserver`` function to run.
        token: The caller's gbserver token.
    """
    from gbcli.utils.gbserver import gbserver_error_reason
    from gbcli.utils.gbserver_errors import GBServerHTTPError

    try:
        return call(token)
    except GBServerHTTPError as exc:
        _fail(f"cannot {action}: {gbserver_error_reason(exc.status_code, exc.detail)}")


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


def _token() -> str:
    """The caller's gbserver token (the channel admin commands need one)."""
    from gbcli.utils.gbcredentials import get_user_token

    return get_user_token()


@cli.command()
@click.argument("name")
def refresh(name):
    """Refresh the server's cache of the channel NAME (admin)."""
    from gbcli.utils.gbserver import channel_refresh

    result = _call(
        f"refresh channel {name!r}",
        lambda token: channel_refresh(token, name),
        _token(),
    )
    states = [state for versions in result["versions"].values() for state in versions.values()]
    counts = {state: states.count(state) for state in ("admitted", "pending", "rejected", "withdrawn")}
    click.echo(f"refreshed {result['channel']} at {result['index_commit']}")
    click.echo(
        f"{counts['admitted']} admitted, {counts['pending']} pending, "
        f"{counts['rejected']} rejected, {counts['withdrawn']} withdrawn"
    )


@cli.command()
@click.argument("name")
@click.argument("step")
@click.argument("version")
def approve(name, step, version):
    """Approve a pending VERSION of the channel NAME's STEP (admin)."""
    if not _VERSION_RE.fullmatch(version):
        _fail("VERSION must be MAJOR.MINOR.PATCH")
    from gbcli.utils.gbserver import channel_approve

    _call(
        f"approve {step} {version} of channel {name!r}",
        lambda token: channel_approve(token, name, step, version),
        _token(),
    )
    click.echo(f"approved {name} {step} {version}")


@cli.command()
@click.argument("name")
@click.argument("step")
@click.argument("version")
@click.option("--reason", required=True, help="Why the version is withdrawn.")
def withdraw(name, step, version, reason):
    """Withdraw VERSION of the channel NAME's STEP, with a reason (admin)."""
    if not _VERSION_RE.fullmatch(version):
        _fail("VERSION must be MAJOR.MINOR.PATCH")
    from gbcli.utils.gbserver import channel_withdraw

    _call(
        f"withdraw {step} {version} of channel {name!r}",
        lambda token: channel_withdraw(token, name, step, version, reason),
        _token(),
    )
    click.echo(f"withdrawn {name} {step} {version} ({reason})")
    _print_builds_that_used(name, step, version)


def _print_builds_that_used(name: str, step: str, version: str) -> None:
    """Print the builds whose step lineage used a just-withdrawn version.

    Stored lineage is never modified by a withdrawal, so the builds that ran
    the version are found by asking the server whose step lineage records it
    (read-only, scoped by the caller's space access — an admin sees every
    build).  The listing is informational: the withdrawal already succeeded,
    so a listing that fails prints a warning and never fails the command.
    """
    from gbcli.utils.gbserver import (
        channel_step_lineage_builds,
        gbserver_error_reason,
    )
    from gbcli.utils.gbserver_errors import GBServerHTTPError

    try:
        result = channel_step_lineage_builds(
            _token(), channel=name, step=step, version=version
        )
    except GBServerHTTPError as exc:
        click.echo(
            "warning: cannot list the builds that used "
            f"{name} {step} {version}: "
            f"{gbserver_error_reason(exc.status_code, exc.detail)}",
            err=True,
        )
        return
    builds = result.get("builds") or []
    if not builds:
        click.echo(f"no build on this server used {name} {step} {version}")
        return
    click.echo(f"builds that used {name} {step} {version}:")
    for build in builds:
        click.echo(
            f"  {build['build_id']} {build['name']} "
            f"{build['space_name']} {build['status']}"
        )


@cli.command()
@click.argument("name")
def status(name):
    """Print the channel NAME's versions and their admission state (admin)."""
    from gbcli.utils.gbserver import channel_status

    result = _call(
        f"read the status of channel {name!r}",
        lambda token: channel_status(token, name),
        _token(),
    )
    click.echo(f"channel {result['channel']} at {result['index_commit']}")
    for step, versions in sorted(result["versions"].items()):
        click.echo(f"{step}:")
        for version, state in sorted(versions.items()):
            click.echo(f"  {version} {state}")
