# SPDX-License-Identifier: Apache-2.0

"""``gb channel`` commands.

The ``init``, ``check``, ``sign`` and ``verify`` commands run without a
gbserver: they are what a channel maintainer runs.  The ``refresh``,
``approve``, ``withdraw`` and ``status`` commands administer the server's
channel cache over its REST API.  The gbcommon.catalogue imports are
deliberately inside the command functions so they never add to ``gb``'s
startup cost.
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
    from requests.exceptions import ConnectionError

    from gbcli.utils.context import server_url
    from gbcli.utils.gbserver import gbserver_error_reason
    from gbcli.utils.gbserver_errors import GBServerHTTPError

    try:
        return call(token)
    except GBServerHTTPError as exc:
        _fail(f"cannot {action}: {gbserver_error_reason(exc.status_code, exc.detail)}")
    except ConnectionError:
        _fail(f"cannot {action}: cannot connect to gbserver at {server_url()}")


@click.group("channel")
def cli():
    """Offline channel index commands for channel maintainers."""


def _readme_skeleton(name: str, fingerprint: str) -> str:
    """The README.md a channel repository starts from."""
    return f"""\
# The {name} channel

This directory is the `{name}` channel's repository.  It holds the channel
index (`channel.yaml`), the channel's public signing keys (`keys/`) and this
README.  The index is the signed list of repositories the channel
distributes steps from and the step versions it offers; the channel name
`{name}` is the namespace of every step in its repositories.

## Files

- `channel.yaml`: the channel index.  It is signed with the key whose public
  half is published as `keys/{fingerprint}.pem`.
- `keys/{fingerprint}.pem`: the channel's public signing key, committed and
  published with the index.
- `.keys/{name}.pem`: the channel's private signing key.  The `.gitignore`
  keeps `.keys/` out of git; keep the key secret and back it up — a lost key
  means re-establishing the channel with a new one.

## Adding a repository

Add an entry under `repositories` in `channel.yaml`:

```yaml
channel: {name}
repositories:
  - uri: https://github.com/<org>/<repo>.git
    signer: <fingerprint of the public key signing the repo's step releases>
    steps:
      eval/score:
        versions: ["1.0.0"]   # an exact list, or
      # eval/judge:
      #   range: ">=1"       # a version range
```

Then check the index and sign it with the channel key:

```shell
gb channel check .
gb channel sign . --key .keys/{name}.pem
```

Commit `channel.yaml` with its `channel.yaml.sig` and push; a deployment
that accepts this channel picks the new index up on its next
`gb channel refresh`.

## Releasing a step

Steps are released from their own repositories, not from here.  The step
author cuts the release with:

```shell
gb step release REPO_ROOT STEP_DIR --key KEY --out OUT
```

which checks the step, writes the signed release record under `OUT` and tags
the release as `<step>/v<version>`.  Once the record and tag are pushed to a
repository the channel lists, add the released version to that repository's
`steps:` in `channel.yaml`, then check, sign and publish the index as above.
"""


def _exclude_keys_dir(root: Path) -> None:
    """Keep ``root/.keys`` out of git: write or extend ``root/.gitignore``.

    Raises:
        OSError: If the file cannot be read or written.
    """
    gitignore = root / ".gitignore"
    if gitignore.exists():
        lines = gitignore.read_text(encoding="utf-8").splitlines()
        if ".keys/" in lines:
            return
        gitignore.write_text("\n".join([*lines, "", ".keys/"]) + "\n", encoding="utf-8")
    else:
        gitignore.write_text(".keys/\n", encoding="utf-8")


@cli.command()
@click.argument("name")
@click.option(
    "--dir",
    "directory",
    type=click.Path(file_okay=False),
    default=".",
    help="The channel repository directory to initialise "
    "[default: the current directory].",
)
def init(name, directory):
    """Initialise the channel NAME's repository skeleton at --dir.

    Writes a channel.yaml (the channel name and an empty repositories list),
    a fresh signing key pair (the private key to .keys/NAME.pem with mode
    0600, kept out of git by a .gitignore, the public key published as
    keys/<fingerprint>.pem) and a README.md, and refuses to overwrite an
    existing channel.yaml.
    """
    from gbcommon.catalogue.channel import ChannelError, parse_channel_index
    from gbcommon.catalogue.signing import (
        SignatureError,
        generate_keypair,
        public_key_fingerprint,
    )

    root = Path(directory)
    index_path = root / "channel.yaml"
    if index_path.exists():
        _fail(f"refusing to overwrite {index_path}")
    # Validate the name through the index parser, so what is written always
    # parses with gbcommon.catalogue.channel.
    try:
        parse_channel_index({"channel": name, "repositories": []}, str(index_path))
    except ChannelError as exc:
        _fail(str(exc))

    private_path = root / ".keys" / f"{name}.pem"
    public_path = root / ".keys" / f"{name}.pub"
    try:
        root.mkdir(parents=True, exist_ok=True)
        generate_keypair(private_path, public_path)
        public_pem = public_path.read_bytes()
        fingerprint = public_key_fingerprint(public_pem)
        published_path = root / "keys" / f"{fingerprint}.pem"
        published_path.parent.mkdir(parents=True, exist_ok=True)
        published_path.write_bytes(public_pem)
        index_path.write_text(
            f"# The {name} channel index: the signed list of repositories the\n"
            f"# channel distributes steps from and the step versions it offers.\n"
            f"# Signed by the key with fingerprint {fingerprint}; the public key\n"
            f"# is published as keys/{fingerprint}.pem.  See README.md.\n"
            f"channel: {name}\n"
            "repositories: []\n",
            encoding="utf-8",
        )
        _exclude_keys_dir(root)
        readme = root / "README.md"
        if not readme.exists():
            readme.write_text(_readme_skeleton(name, fingerprint), encoding="utf-8")
    except (OSError, UnicodeDecodeError, SignatureError) as exc:
        _fail(f"cannot initialise channel {name!r} at {root}: {exc}")
    click.echo(f"initialised channel {name} at {root}")
    click.echo(f"channel index: {index_path}")
    click.echo(f"private key:   {private_path}")
    click.echo(f"public key:    {published_path}")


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
    click.echo(
        f"verified channel {index.channel}; {len(index.repositories)} repositories"
    )


def _token() -> str:
    """The caller's gbserver token (the channel admin commands need one)."""
    from gbcli.utils.gbcredentials import get_user_token

    return get_user_token()


# ---------------------------------------------------------------------------
# Offline distribution commands (no gbserver needed)
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("directory", type=click.Path(file_okay=False))
@click.option(
    "--version",
    required=True,
    help="The index's MAJOR.MINOR.PATCH version; on an index server it "
    "orders the published indexes.",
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
    help="Build a wheel carrying the channel repository's tree.",
)
@click.option(
    "--oci/--no-oci",
    default=True,
    help="Build an OCI image layout carrying the channel repository's tree.",
)
def package(directory, version, out, wheel, oci):
    """Build distribution artifacts of the signed index at DIRECTORY.

    The artifacts carry the channel repository's tree — channel.yaml, its
    signature and the keys/ it carries, minus git metadata and the private
    .keys/ — so a server that cannot reach git accepts the channel from an
    OCI registry or a Python package index and verifies the index exactly as
    it does a git checkout.  The channel.yaml.sig must exist next to the
    index (gb channel sign writes it).
    """
    from gbcommon.catalogue.channel import ChannelError, load_channel_index
    from gbcommon.catalogue.distribution import (
        DistributionError,
        build_channel_oci_layout,
        build_channel_wheel,
    )

    if not wheel and not oci:
        _fail("nothing to build: pass --wheel and/or --oci")
    path = Path(directory)
    signature_path = path / "channel.yaml.sig"
    try:
        index = load_channel_index(path)
    except ChannelError as exc:
        _fail(str(exc))
    try:
        signature = signature_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        _fail(f"no {signature_path}; run: gb channel sign .")
    except (OSError, UnicodeDecodeError) as exc:
        _fail(f"cannot read {signature_path}: {exc}")
    if not signature:
        _fail(f"{signature_path} is empty; run: gb channel sign .")
    try:
        wheel_path = layout_path = None
        if wheel:
            wheel_path = build_channel_wheel(path, index.channel, version, Path(out))
        if oci:
            layout_path = build_channel_oci_layout(
                path, index.channel, version, Path(out)
            )
    except (DistributionError, OSError) as exc:
        _fail(str(exc))
    if wheel_path is not None:
        click.echo(str(wheel_path))
    if layout_path is not None:
        click.echo(str(layout_path))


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
    help="The repository path, e.g. acme/channel.",
)
@click.option(
    "--tag",
    default="index",
    show_default=True,
    help="The tag to create or update; a server accepting the channel from "
    "an OCI location reads this tag.",
)
def push_oci(layout, registry, repository, tag):
    """Push a channel index OCI layout to a registry."""
    from gbcommon.catalogue.distribution import DistributionError
    from gbcommon.catalogue.distribution import push_oci as push

    try:
        digest = push(Path(layout), registry, repository, tag)
    except (DistributionError, OSError) as exc:
        _fail(str(exc))
    click.echo(f"pushed {registry}/{repository}:{tag}@{digest}")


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
    """Upload a channel index wheel to a Python package index."""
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
    states = [
        state for versions in result["versions"].values() for state in versions.values()
    ]
    counts = {
        state: states.count(state)
        for state in ("admitted", "pending", "rejected", "withdrawn", "held")
    }
    click.echo(f"refreshed {result['channel']} at {result['index_commit']}")
    click.echo(
        f"{counts['admitted']} admitted, {counts['pending']} pending, "
        f"{counts['rejected']} rejected, {counts['withdrawn']} withdrawn, "
        f"{counts['held']} held"
    )
    # A version whose release record no longer verifies is held with a
    # reason: the refresh reports each one.
    for step, versions in sorted((result.get("held") or {}).items()):
        for version, reason in sorted(versions.items()):
            click.echo(f"held {step} {version}: {reason}")
    # A version no release could be read for has no state yet.
    for step, versions in sorted((result.get("skipped") or {}).items()):
        for version, reason in sorted(versions.items()):
            click.echo(f"not judged {step} {version}: {reason}")


@cli.command()
@click.argument("name")
@click.argument("step")
@click.argument("version")
def approve(name, step, version):
    """Approve a pending (or held) VERSION of the channel NAME's STEP (admin).

    A held version is re-verified first: the approval refuses while its
    release record still does not verify.
    """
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
    from requests.exceptions import ConnectionError

    from gbcli.utils.context import server_url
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
    except ConnectionError:
        click.echo(
            "warning: cannot list the builds that used "
            f"{name} {step} {version}: cannot connect to gbserver at "
            f"{server_url()}",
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
    if result.get("signer_pinned") is False:
        # A channel accepted without a pinned signer (a development
        # server only): say so, or the relaxation reads as configured.
        click.echo("signer not pinned")
    held = result.get("held") or {}
    for step, versions in sorted(result["versions"].items()):
        click.echo(f"{step}:")
        for version, state in sorted(versions.items()):
            if state == "held":
                reason = held.get(step, {}).get(version, "")
                suffix = f" ({reason})" if reason else ""
                click.echo(f"  {version} held{suffix}")
            else:
                click.echo(f"  {version} {state}")
