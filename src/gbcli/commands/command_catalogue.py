# SPDX-License-Identifier: Apache-2.0

"""Offline ``gb catalogue`` commands.

These run without a gbserver: they are what a catalogue's CI (``check``,
``diff``), its release job (``keygen``, ``release``, ``verify``,
``package``, ``publish-pypi``, ``push-oci``, ``push-release-referrer``,
``mirror``, ``fetch``) and a security team approving a release
(``approve``) run.  The
gbcommon.catalogue imports are deliberately inside the command functions so
they never add to ``gb``'s startup cost.
"""

import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import NoReturn

import click

from gbcommon.catalogue.mappings import (
    RESERVED_CATALOGUE_NAME,
    is_valid_namespace,
    is_valid_target,
)

_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_RECORD_NAME_RE = re.compile(r"([0-9]+\.[0-9]+\.[0-9]+)\.json")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_CREDENTIAL_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
# A top-level YAML key: starts in column 0, is not a comment or a sequence
# entry, and has a colon followed by whitespace or end of line.
_TOP_LEVEL_KEY_RE = re.compile(
    r"""^("(?:[^"\\\n]|\\.)*"|'(?:[^'\n]|'')*'|[^\s#\-"'][^:\n]*?)[ \t]*:(?:\s|$)"""
)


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


def _version_key(version: str) -> tuple[int, int, int]:
    """The sort key of a ``MAJOR.MINOR.PATCH`` version."""
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def _record_versions(uri: str) -> list[str]:
    """List the versions with a ``<version>.json`` and ``.sig`` at ``uri``'s tip.

    The records repo is read exactly as :func:`gbserver.catalogue.store.fetch_git_record`
    reads it: a depth-1 fetch of the default branch's tip, through the same
    URL and credential attempts.  Only root-level ``x.y.z`` records count.

    Args:
        uri: The records repo uri (``git+https``, ``git+ssh`` or ``git+file``).

    Returns:
        The versions, in ascending semantic-version order.

    Raises:
        FetchError: If the repo cannot be fetched.
    """
    from gbserver.catalogue.store import (  # pylint: disable=protected-access
        FetchError,
        _fetch_urls,
        _run_git,
    )

    work = Path(tempfile.mkdtemp(prefix="gb-records-"))
    try:
        errors: list[str] = []
        for label, url, env in _fetch_urls(uri):
            try:
                _run_git(["init", "-q", "."], work, {})
                _run_git(
                    ["fetch", "-q", "--depth", "1", "--no-tags", url, "HEAD"],
                    work,
                    env,
                )
                listing = _run_git(["ls-tree", "--name-only", "FETCH_HEAD"], work, {})
            except FetchError as exc:
                errors.append(f"{label}: {exc}")
                shutil.rmtree(work, ignore_errors=True)
                work.mkdir()
                continue
            names = set(listing.decode("utf-8", "replace").splitlines())
            versions = []
            for name in names:
                match = _RECORD_NAME_RE.fullmatch(name)
                if match and f"{match.group(1)}.sig" in names:
                    versions.append(match.group(1))
            return sorted(versions, key=_version_key)
        raise FetchError("; ".join(errors) or f"cannot fetch {uri}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _select_version(records_uri: str, requested: str | None) -> str:
    """The version to pin: ``requested``, or the highest one in the records repo.

    Args:
        records_uri: The records repo uri.
        requested: The ``--version`` value, or None.

    Returns:
        The selected version.

    Exits with a one-line error when ``requested`` is malformed or no record
    can be listed.
    """
    if requested is not None:
        if not _VERSION_RE.fullmatch(requested):
            _fail("--version must be MAJOR.MINOR.PATCH")
        return requested
    from gbserver.catalogue.store import FetchError

    try:
        versions = _record_versions(records_uri)
    except FetchError as exc:
        _fail(str(exc))
    if not versions:
        _fail(f"no release records found at the tip of {records_uri}")
    return versions[-1]


def _fetch_release(records_uri: str, version: str, trusts: tuple[str, ...]):
    """Fetch and parse the record of ``version``, verifying it when trusted.

    Args:
        records_uri: The records repo uri.
        version: The version to fetch.
        trusts: ``NAME=PUBLIC_PEM`` entries; empty means do not verify.

    Returns:
        ``(record, signer)``; ``signer`` is None when no ``--trust`` was given.

    Exits with a one-line error when the record cannot be fetched, parsed or
    verified.
    """
    from gbcommon.catalogue.release import ReleaseError, ReleaseRecord
    from gbcommon.catalogue.signing import SignatureError, verify_release
    from gbserver.catalogue.store import FetchError, fetch_git_record

    signers = _trusted_signers(trusts)
    try:
        record_json, signature = fetch_git_record(records_uri, "", version)
    except FetchError as exc:
        _fail(str(exc))
    signer = None
    try:
        if signers:
            signer = verify_release(record_json, signature, signers)
        record = ReleaseRecord.from_json(record_json)
    except (SignatureError, ReleaseError) as exc:
        _fail(str(exc))
    if record.version != version:
        _fail(f"record {version} names version {record.version}")
    return record, signer


def _uri_channel(uri: str) -> str:
    """``pypi``, ``oci`` or ``git`` (anything else) for a catalogue uri."""
    scheme = uri.split(":", 1)[0].lower()
    if scheme in ("pypi+https", "pypi+http"):
        return "pypi"
    if scheme == "oci":
        return "oci"
    return "git"


def _pypi_uri(uri: str, requested: str | None) -> str:
    """The pin uri of a PyPI catalogue: ``uri`` ending in ``==<version>``.

    ``uri`` may name the version or not; ``--version`` must then agree with
    it or supply it.  Exits with a one-line error otherwise.
    """
    if requested is not None and not _VERSION_RE.fullmatch(requested):
        _fail("--version must be MAJOR.MINOR.PATCH")
    identity, sep, version = uri.partition("==")
    if sep and requested and requested != version:
        _fail(f"--version {requested} differs from the uri's version {version}")
    if not sep and not requested:
        _fail("a pypi catalogue needs --version or a uri ending in ==<version>")
    return f"{identity}=={version if sep else requested}"


def _bundle_release(uri: str, trusts: tuple[str, ...], records: str | None):
    """Fetch and check the release a PyPI or OCI pin names.

    The wheel or artifact is fetched anonymously.  Its record is the one it
    carries; for a tree-only OCI artifact, the first release referrer of its
    digest that verifies (any, without ``--trust``), else the record of its
    version in ``records``.  With ``--trust`` the record's signature is
    verified; the tree is always checked against the record.

    Returns:
        ``(record, signer, digest)``: ``signer`` is None without ``--trust``;
        ``digest`` is the wheel's ``sha256:<hex>`` for PyPI, "" for OCI.

    Exits with a one-line error when anything does not fetch or check.
    """
    import hashlib

    from gbcommon.catalogue.distribution import (
        RECORD_MEDIA_TYPE,
        DistributionError,
        fetch_wheel,
        list_referrers,
        pull_oci,
        pull_referrer,
        unpack_wheel,
    )
    from gbcommon.catalogue.release import ReleaseError, ReleaseRecord, verify_tree
    from gbcommon.catalogue.signing import SignatureError, verify_release
    from gbserver.catalogue.config import parse_bundle_uri
    from gbserver.catalogue.store import FetchError, fetch_git_record

    try:
        pin = parse_bundle_uri(uri)
    except ValueError as exc:
        _fail(str(exc))
    signers = _trusted_signers(trusts)
    work = Path(tempfile.mkdtemp(prefix="gb-catalogue-add-"))
    try:
        digest = ""
        try:
            if pin.channel == "pypi":
                wheel = fetch_wheel(pin.base_url, pin.name, pin.version, work / "dl")
                digest = "sha256:" + hashlib.sha256(wheel.read_bytes()).hexdigest()
                bundle = unpack_wheel(wheel, work / "unpacked")
            else:
                bundle = pull_oci(pin.base_url, pin.name, pin.digest, work)
        except DistributionError as exc:
            _fail(str(exc))
        candidates = []
        if bundle.record_json:
            candidates.append((bundle.record_json, bundle.signature))
        elif pin.channel == "oci":
            try:
                for descriptor in list_referrers(
                    pin.base_url, pin.name, pin.digest, RECORD_MEDIA_TYPE
                ):
                    candidates.append(
                        pull_referrer(
                            pin.base_url,
                            pin.name,
                            descriptor["digest"],
                            RECORD_MEDIA_TYPE,
                        )
                    )
            except DistributionError as exc:
                _fail(str(exc))
        if not candidates and records:
            version = _select_version(records, None)
            try:
                candidates.append(fetch_git_record(records, "", version))
            except FetchError as exc:
                _fail(str(exc))
        if not candidates:
            _fail(f"{uri} carries no release record and has no release referrer")
        errors = []
        for record_json, signature in candidates:
            try:
                signer = (
                    verify_release(record_json, signature, signers) if signers else None
                )
                record = ReleaseRecord.from_json(record_json)
                verify_tree(bundle.tree, record)
            except (SignatureError, ReleaseError) as exc:
                errors.append(str(exc))
                continue
            break
        else:
            _fail("; ".join(errors))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if pin.channel == "pypi":
        if record.version != pin.version:
            _fail(
                f"the wheel's record names version {record.version}, not {pin.version}"
            )
        expected = f"gb-catalogue-{record.catalogue}"
        if re.sub(r"[-_.]+", "-", pin.name).lower() != expected:
            _fail(f"package {pin.name} does not hold catalogue {record.catalogue}")
    return record, signer, digest


def _fetch_old_record(records_uri: str, version: str):
    """Fetch the record of the currently pinned version, without verifying it.

    Args:
        records_uri: The records repo uri.
        version: The pinned version.

    Returns:
        The parsed record.

    Exits with a one-line error when the old record is unavailable.
    """
    from gbcommon.catalogue.release import ReleaseError, ReleaseRecord
    from gbserver.catalogue.store import FetchError, fetch_git_record

    try:
        record_json, _signature = fetch_git_record(records_uri, "", version)
        record = ReleaseRecord.from_json(record_json)
    except (FetchError, ReleaseError) as exc:
        _fail(f"cannot read the pinned release {version}: {exc}")
    if record.version != version:
        _fail(f"record {version} names version {record.version}")
    return record


def _read_space(path: Path) -> tuple[str, list[dict]]:
    """Read a space.yaml and its ``catalogues:`` entries.

    Args:
        path: The space.yaml path.

    Returns:
        ``(text, entries)``; a missing file is empty with no entries.  The
        entries are plain dicts, so writing them back keeps every field.

    Exits with a one-line error when the file is unreadable or malformed.
    """
    import yaml

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "", []
    except (OSError, UnicodeDecodeError) as exc:
        _fail(f"cannot read {path}: {exc}")
    if sum(1 for line in text.splitlines() if _top_level_key(line) == "catalogues") > 1:
        _fail(f"{path}: more than one top-level catalogues: key; keep one")
    try:
        data = yaml.safe_load(text) if text.strip() else None
    except yaml.YAMLError as exc:
        _fail(f"{path}: invalid YAML: {exc}")
    if data is None:
        return text, []
    if not isinstance(data, dict):
        _fail(f"{path}: expected a YAML mapping")
    raw = data.get("catalogues")
    if raw is None:
        return text, []
    if not isinstance(raw, list):
        _fail(f"{path}: catalogues must be a list")
    entries = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            _fail(f"{path}: catalogues[{index}] must be a mapping")
        entries.append(dict(item))
    return text, entries


def _top_level_key(line: str) -> str | None:
    """The top-level YAML key a line starts, or None."""
    match = _TOP_LEVEL_KEY_RE.match(line)
    if not match:
        return None
    key = match.group(1).strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in "\"'":
        key = key[1:-1]
    return key


def _catalogues_block(entries: list[dict]) -> str:
    """Render the ``catalogues:`` block for ``entries``."""
    import yaml

    if not entries:
        return "catalogues: []\n"
    return "catalogues:\n" + yaml.safe_dump(entries, sort_keys=False)


def _mappings_block(mappings: dict) -> str:
    """Render the ``catalogue_mappings:`` block for ``mappings``.

    An empty mapping renders as no block at all: the key is removed rather
    than left holding ``{}``.
    """
    import yaml

    if not mappings:
        return ""
    # Indent the YAML dump so it nests under catalogue_mappings:
    dumped = yaml.safe_dump(mappings, sort_keys=True)
    indented = "".join("  " + line for line in dumped.splitlines(keepends=True))
    return "catalogue_mappings:\n" + indented


def _replace_top_level(text: str, key: str, block: str) -> str:
    """Replace the top-level ``key:`` block, leaving every other line.

    The block runs from the ``key:`` line to the next top-level key or end of
    file.  When there is no such key, ``block`` is appended (nothing changes
    when ``block`` is empty).  An empty ``block`` removes an existing block.

    Args:
        text: The whole space.yaml.
        key: The top-level key whose block is replaced.
        block: The rendered replacement block ("" removes the key).

    Returns:
        The edited text.
    """
    lines = text.splitlines(keepends=True)
    if sum(1 for line in lines if _top_level_key(line) == key) > 1:
        _fail(f"space.yaml has more than one top-level {key}: key; keep one")
    start = None
    for index, line in enumerate(lines):
        if _top_level_key(line) == key:
            start = index
            break
    if start is None:
        if not block:
            return text
        if text and not text.endswith(("\n", "\r")):
            text += "\n"
        return text + block
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if _top_level_key(lines[index]) is not None:
            end = index
            break
    # Column-0 comments and blank lines just above the next key belong to it.
    while end > start + 1 and (
        not lines[end - 1].strip() or lines[end - 1].startswith("#")
    ):
        end -= 1
    return "".join(lines[:start]) + block + "".join(lines[end:])


def _replace_catalogues(text: str, entries: list[dict]) -> str:
    """Replace the top-level ``catalogues:`` block, leaving every other line."""
    return _replace_top_level(text, "catalogues", _catalogues_block(entries))


def _validate_entries(entries: list[dict], path: Path) -> None:
    """Validate the new ``catalogues:`` list as the server would read it.

    Args:
        entries: The entries to validate.
        path: The space.yaml, for the error message.

    Exits with a one-line error when an entry is invalid.
    """
    from gbserver.catalogue.config import CatalogueError, parse_catalogue_entries

    try:
        parse_catalogue_entries(entries)
    except CatalogueError as exc:
        _fail(f"{path}: {exc}")


def _checked_space_text(path: Path, old: str, new: str, key: str, value) -> str:
    """Return ``new`` if it loads back as ``old`` with only ``key`` changed.

    Exits with a one-line error, writing nothing, when the edit would leave a
    file that does not parse, is not a mapping, or changes any other key.
    """
    import yaml

    try:
        before = (yaml.safe_load(old) if old.strip() else None) or {}
        after = yaml.safe_load(new)
    except yaml.YAMLError as exc:
        _fail(f"{path}: the edit would not leave valid YAML ({exc}); nothing written")
    if not isinstance(before, dict) or not isinstance(after, dict):
        _fail(f"{path}: expected a YAML mapping; nothing written")
    if {k: v for k, v in before.items() if k != key} != {
        k: v for k, v in after.items() if k != key
    } or (after.get(key) or None) != (value or None):
        _fail(f"{path}: the edit would change more than {key}:; nothing written")
    return new


def _write_space(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically, keeping its permissions.

    Args:
        path: The space.yaml.
        text: The complete new content.

    Exits with a one-line error when the file cannot be written.
    """
    import os

    try:
        mode = path.stat().st_mode & 0o7777
    except OSError:
        mode = None
    tmp = None
    try:
        descriptor, tmp = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
        )
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(text.encode("utf-8"))
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError as exc:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        _fail(f"cannot write {path}: {exc}")


def _entry_key(entry: dict) -> str:
    """The key a ``catalogues:`` entry is filed under: ``name``, else ``catalogue``."""
    return str(entry.get("name") or entry.get("catalogue") or "")


def _entry_index(entries: list[dict], key: str) -> int | None:
    """The index of the first ``catalogues:`` entry keyed ``key``, if any."""
    return next((i for i, entry in enumerate(entries) if _entry_key(entry) == key), None)


def _is_source_uri(value: str) -> bool:
    """Whether ``value`` is a source URI rather than a local catalogue key."""
    return "://" in value and not any(
        c.isspace() or c == "\\" or ord(c) < 0x20 for c in value
    )


def _valid_key(name: str) -> bool:
    """Whether a NAME argument is a local name or a source URI (alias by source)."""
    return bool(_NAME_RE.fullmatch(name)) or _is_source_uri(name)


def _verification_suffix(signer: str | None) -> str:
    """The summary-line ending for a verified or unverified release."""
    if signer:
        return f"signed by {signer}"
    return "release was not verified"


def _print_step_changes(old_record, new_record) -> None:
    """Print the steps whose content hash changed, and the added/removed ones.

    Args:
        old_record: The previously pinned release record.
        new_record: The newly pinned release record.
    """
    old = {(step.name, step.major): step for step in old_record.steps}
    new = {(step.name, step.major): step for step in new_record.steps}
    for key in sorted(old.keys() & new.keys()):
        if old[key].content_hash != new[key].content_hash:
            click.echo(
                f"changed {key[0]}@{key[1]} "
                f"{old[key].content_hash} -> {new[key].content_hash}"
            )
    for key in sorted(new.keys() - old.keys()):
        click.echo(f"added {key[0]}@{key[1]} {new[key].content_hash}")
    for key in sorted(old.keys() - new.keys()):
        click.echo(f"removed {key[0]}@{key[1]} {old[key].content_hash}")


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
    "--source",
    required=True,
    help="The git URI of the repo the release is cut from, e.g. "
    "https://git.example.com/acme/eval-steps; stored canonical in the signed "
    "record, where servers match it against their signers' sources.",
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
def release(root, commit, source, key, out, force):
    """Build and sign a release record for a catalogue tree."""
    from gbcommon.catalogue.release import ReleaseError, build_release_record
    from gbcommon.catalogue.signing import SignatureError, sign_blob

    if not _COMMIT_RE.fullmatch(commit):
        _fail("--commit must be 40 lowercase hex characters")
    try:
        record = build_release_record(Path(root), commit, source=source)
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
    click.echo(f"source {record.source}")
    click.echo(f"{len(record.steps)} steps")
    for step in record.steps:
        click.echo(f"{step.name}@{step.major} {step.content_hash}")


@cli.command()
@click.option(
    "--record",
    "record_file",
    required=True,
    type=click.Path(dir_okay=False),
    help="The exact signed release record JSON to approve.",
)
@click.option(
    "--signature",
    "signature_file",
    required=True,
    type=click.Path(dir_okay=False),
    help="The release record's signature; refused if --key signed it.",
)
@click.option(
    "--key",
    required=True,
    type=click.Path(dir_okay=False),
    help="The approver's PEM private key.",
)
@click.option(
    "--approver",
    required=True,
    help="Who approves, written as approved_by (informational).",
)
@click.option(
    "--out",
    type=click.Path(file_okay=False),
    help="Directory to write <catalogue>/<version>.json and .sig into.",
)
@click.option(
    "--oci-registry",
    help="Also push the approval as an OCI referrer to this registry's base URL.",
)
@click.option(
    "--oci-repository",
    help="The repository of the artifact the approval refers to.",
)
@click.option(
    "--digest",
    help="The sha256 manifest digest of the artifact the approval refers to.",
)
def approve(
    record_file,
    signature_file,
    key,
    approver,
    out,
    oci_registry,
    oci_repository,
    digest,
):
    """Sign an approval of a release record.

    Writes it to --out, pushes it as an OCI referrer of --digest, or both.
    Checks no trust: the release signature is read only to refuse an approval
    signed with the key that signed the release.
    """
    oci = (oci_registry, oci_repository, digest)
    if any(oci) and not all(oci):
        _fail("--oci-registry, --oci-repository and --digest go together")
    if digest and not _DIGEST_RE.fullmatch(digest):
        _fail("--digest must be sha256:<64 lowercase hex>")
    if not out and not oci_registry:
        _fail("nowhere to write the approval: pass --out and/or --oci-registry")
    from cryptography.hazmat.primitives import serialization

    from gbcommon.catalogue.approval import ApprovalError, build_approval
    from gbcommon.catalogue.signing import SignatureError, sign_blob, verify_blob

    try:
        record_json = Path(record_file).read_bytes()
        release_signature = Path(signature_file).read_text(encoding="utf-8")
        private_pem = Path(key).read_bytes()
    except (OSError, UnicodeDecodeError) as exc:
        _fail(f"cannot read input: {exc}")
    try:
        approval = build_approval(record_json, approver)
    except ApprovalError as exc:
        _fail(str(exc))
    try:
        private_key = serialization.load_pem_private_key(private_pem, password=None)
        public_pem = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    except (TypeError, ValueError) as exc:
        _fail(f"cannot load private key: {exc}")
    try:
        verify_blob(record_json, release_signature.strip(), public_pem)
    except SignatureError:
        pass
    else:
        _fail("--key signed the release; an approval needs a second key")
    data = approval.to_canonical_json()
    try:
        signature = sign_blob(data, private_pem)
    except SignatureError as exc:
        _fail(str(exc))
    if out:
        approval_path = Path(out) / approval.catalogue / f"{approval.version}.json"
        signature_path = approval_path.with_suffix(".sig")
        approval_path.parent.mkdir(parents=True, exist_ok=True)
        approval_path.write_bytes(data)
        signature_path.write_text(signature + "\n", encoding="ascii")
        click.echo(str(approval_path))
        click.echo(str(signature_path))
    if oci_registry:
        from gbcommon.catalogue.distribution import (
            APPROVAL_MEDIA_TYPE,
            DistributionError,
            push_referrer,
        )

        try:
            referrer = push_referrer(
                oci_registry,
                oci_repository,
                digest,
                APPROVAL_MEDIA_TYPE,
                data,
                APPROVAL_MEDIA_TYPE,
                signature,
            )
        except DistributionError as exc:
            _fail(str(exc))
        click.echo(f"pushed approval {referrer} of {oci_repository}@{digest}")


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
@click.option(
    "--oci-tree-only",
    is_flag=True,
    help=(
        "Put only the tree in the OCI layout; publish the record with "
        "push-release-referrer."
    ),
)
def package(root, record, signature, out, wheel, oci, oci_tree_only):
    """Build release artifacts (wheel, OCI layout) from a catalogue tree."""
    from gbcommon.catalogue.distribution import (
        DistributionError,
        build_oci_layout,
        build_wheel,
    )
    from gbcommon.catalogue.release import ReleaseError, ReleaseRecord, verify_tree

    if not wheel and not oci:
        _fail("nothing to build: pass --wheel and/or --oci")
    if oci_tree_only and not oci:
        _fail("--oci-tree-only needs --oci")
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
                Path(root),
                record_bytes,
                signature_b64,
                Path(out),
                tree_only=oci_tree_only,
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


@cli.command("push-release-referrer")
@click.option("--registry", required=True, help="The registry's base URL.")
@click.option("--repository", required=True, help="The repository path.")
@click.option(
    "--digest",
    required=True,
    help="The sha256 manifest digest of the artifact the release refers to.",
)
@click.option(
    "--record",
    required=True,
    type=click.Path(dir_okay=False),
    help="The exact signed release record JSON.",
)
@click.option(
    "--signature",
    required=True,
    type=click.Path(dir_okay=False),
    help="The base64 signature file for the record.",
)
def push_release_referrer(registry, repository, digest, record, signature):
    """Attach a release record and its signature to an artifact as a referrer."""
    from gbcommon.catalogue.distribution import (
        RECORD_MEDIA_TYPE,
        DistributionError,
        push_referrer,
    )
    from gbcommon.catalogue.release import ReleaseError, ReleaseRecord

    if not _DIGEST_RE.fullmatch(digest):
        _fail("--digest must be sha256:<64 lowercase hex>")
    try:
        record_bytes = Path(record).read_bytes()
        signature_b64 = Path(signature).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        _fail(f"cannot read release record or signature: {exc}")
    try:
        ReleaseRecord.from_json(record_bytes)
    except ReleaseError as exc:
        _fail(str(exc))
    try:
        referrer = push_referrer(
            registry,
            repository,
            digest,
            RECORD_MEDIA_TYPE,
            record_bytes,
            RECORD_MEDIA_TYPE,
            signature_b64,
        )
    except DistributionError as exc:
        _fail(str(exc))
    click.echo(f"pushed release {referrer} of {repository}@{digest}")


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


@cli.command()
@click.argument("space_yaml", type=click.Path(dir_okay=False))
@click.argument("name", required=False)
@click.option(
    "--uri",
    required=True,
    help=(
        "The catalogue URI to pin: git+https://..., "
        "pypi+https://<index>/<package>[==<version>] or "
        "oci://<registry>/<repository>@sha256:<hex>."
    ),
)
@click.option(
    "--records",
    metavar="GIT_URI",
    help=(
        "The records repo holding <version>.json and <version>.sig; required "
        "for a git catalogue unless --branch is given, a fallback for a tree-only OCI artifact."
    ),
)
@click.option(
    "--version",
    help=(
        "The release version to pin; for git the highest in the records repo "
        "by default, for PyPI the uri's."
    ),
)
@click.option(
    "--trust",
    "trusts",
    multiple=True,
    metavar="NAME=PUBLIC_PEM",
    help="A trusted signer as NAME=PUBLIC_PEM; repeat for more than one.",
)
@click.option(
    "--credential",
    metavar="SECRET_NAME",
    help="The space secret holding the git token of a private catalogue.",
)
@click.option(
    "--branch",
    metavar="BRANCH",
    help="Follow BRANCH of the catalogue, unreleased and unverified (a "
    "development pin, refused by production servers).",
)
@click.option(
    "--as",
    "as_name",
    metavar="NAME|SOURCE",
    help=(
        "File the catalogue under this local key: a local NAME, or the "
        "catalogue's source URI (an alias by source).  Defaults to NAME, "
        "else the release record's catalogue name."
    ),
)
def add(space_yaml, name, uri, records, version, trusts, credential, branch, as_name):
    """Pin a catalogue in SPACE_YAML from its release records, or to a branch.

    NAME is the catalogue name to pin; it defaults to the release record's
    catalogue name and, when given, must match it.  The entry is filed under
    NAME, ``--as`` (a local name, or the catalogue's source URI to alias it
    by source), else the record's catalogue name.  The record's ``catalogue``
    and ``source`` are written on the entry.  A key that is already pinned
    may be re-added only while it is pinned to a branch: the new pin
    replaces it.
    """
    from gbcommon.catalogue.overrides import is_valid_branch

    for value in (name, as_name):
        if value is not None and not _valid_key(value):
            _fail(f"invalid catalogue name {value!r}")
    if credential and not _CREDENTIAL_RE.fullmatch(credential):
        _fail(
            f"--credential must be an env-var-like name ([A-Z_][A-Z0-9_]*), "
            f"got {credential!r}"
        )
    if branch is not None:
        if records or version or trusts:
            _fail(
                "--branch pins no release: do not give --records, --version or --trust"
            )
        if not is_valid_branch(branch):
            _fail(f"invalid branch name {branch!r}")
        if _uri_channel(uri) != "git":
            _fail("--branch applies to git catalogues only")
        key = as_name or name
        if key is None:
            _fail("a branch pin needs NAME or --as")
        if not _NAME_RE.fullmatch(key):
            _fail("a branch pin's key must be a local catalogue name")
        if as_name is not None and name is not None and as_name != name:
            _fail("give the branch pin's key once: NAME or --as, not both")
    elif not records and _uri_channel(uri) == "git":
        _fail("--records is required unless --branch is given")
    path = Path(space_yaml)
    text, entries = _read_space(path)
    record = signer = None
    digest = ""
    if branch is not None:
        index = _entry_index(entries, key)
        if index is not None and not entries[index].get("branch"):
            _fail(
                f"catalogue name {key!r} is already pinned in {path}; "
                f"use 'gb catalogue update' to move it"
            )
        entry = {"name": key, "uri": uri, "branch": branch}
    else:
        channel = _uri_channel(uri)
        if channel == "pypi":
            uri = _pypi_uri(uri, version)
        if channel in ("pypi", "oci"):
            record, signer, digest = _bundle_release(uri, trusts, records)
            if version is not None and record.version != version:
                _fail(f"{uri} holds version {record.version}, not {version}")
        else:
            selected = _select_version(records, version)
            record, signer = _fetch_release(records, selected, trusts)
        catalogue = record.catalogue
        if catalogue == RESERVED_CATALOGUE_NAME:
            _fail(
                "the catalogue name "
                f"{RESERVED_CATALOGUE_NAME!r} is reserved for the "
                "Granite.build project"
            )
        if as_name is not None:
            if name is not None and name != catalogue:
                _fail(
                    f"the release names catalogue {catalogue}, not {name}; "
                    f"use --as {name} to alias it"
                )
            key = as_name
        else:
            # NAME is the local key too: a name other than the record's
            # catalogue aliases the catalogue under that local key.
            key = name or catalogue
        if key == RESERVED_CATALOGUE_NAME:
            _fail(
                "the catalogue name "
                f"{RESERVED_CATALOGUE_NAME!r} is reserved for the "
                "Granite.build project"
            )
        record_source = record.source
        if _is_source_uri(key):
            if not record_source:
                _fail(
                    "the release record names no source: it cannot be aliased "
                    "by source"
                )
            if key != record_source:
                _fail(
                    f"the release names source {record_source}, not {key}; "
                    "alias it by its source uri or use a local --as name"
                )
        index = _entry_index(entries, key)
        if index is not None and not entries[index].get("branch"):
            _fail(
                f"catalogue name {key!r} is already pinned in {path}; use "
                f"'gb catalogue update' to move it, or alias the new one by "
                "passing a different NAME (a local name or its source uri)"
            )
        entry = {"uri": uri, "version": record.version, "commit": record.commit}
        if key != catalogue:
            entry["name"] = key
        entry["catalogue"] = catalogue
        if record_source:
            entry["source"] = record_source
        if digest:
            entry["digest"] = digest
    dropped = ""
    if credential:
        entry["credential"] = credential
    elif index is not None and entries[index].get("credential"):
        if entries[index].get("uri") == uri:
            # Moving a branch pin of the same uri keeps its credential.
            entry["credential"] = entries[index]["credential"]
        else:
            # A new uri may be another host: the space's secret is not sent
            # there unless --credential names it again.
            dropped = str(entries[index]["credential"])
    new_entries = list(entries)
    if index is None:
        new_entries.append(entry)
    else:
        new_entries[index] = entry
    _validate_entries(new_entries, path)
    _write_space(
        path,
        _checked_space_text(
            path,
            text,
            _replace_catalogues(text, new_entries),
            "catalogues",
            new_entries,
        ),
    )
    access = f"; credential {entry['credential']}" if entry.get("credential") else ""
    if dropped:
        access += (
            f"; credential {dropped} dropped because the uri changed "
            "(give --credential to keep it)"
        )
    if record is None:
        label = f"{name} " if name is not None else ""
        click.echo(
            f"added {label}branch {branch} (development pin: unreleased, "
            f"unverified, refused by production servers){access}"
        )
        return
    click.echo(
        f"added {key} {record.version} ({record.commit}) "
        f"{_verification_suffix(signer)}{access}"
    )
    for step in record.steps:
        click.echo(f"{step.name}@{step.major} {step.content_hash}")


@cli.command()
@click.argument("space_yaml", type=click.Path(dir_okay=False))
@click.argument("name")
@click.option(
    "--records",
    metavar="GIT_URI",
    help=(
        "The records repo holding <version>.json and <version>.sig; required "
        "for a git catalogue, a fallback for a tree-only OCI artifact."
    ),
)
@click.option(
    "--version",
    help=(
        "The release version to move to; for git the highest in the records "
        "repo by default; required for PyPI."
    ),
)
@click.option(
    "--digest",
    help="The sha256 manifest digest to move an OCI catalogue to.",
)
@click.option(
    "--trust",
    "trusts",
    multiple=True,
    metavar="NAME=PUBLIC_PEM",
    help="A trusted signer as NAME=PUBLIC_PEM; repeat for more than one.",
)
def update(space_yaml, name, records, version, digest, trusts):
    """Move the catalogue pinned under NAME in SPACE_YAML to another release.

    The entry keeps its key, its ``catalogue`` and its ``source``: a release
    that names another catalogue or source is refused.
    """
    path = Path(space_yaml)
    text, entries = _read_space(path)
    index = _entry_index(entries, name)
    if index is None:
        _fail(
            f"catalogue {name!r} is not pinned in {path}; "
            f"use 'gb catalogue add' to add it"
        )
    old_entry = entries[index]
    if old_entry.get("branch"):
        _fail(
            f"catalogue {name!r} is pinned to branch {old_entry['branch']!r}, "
            f"not a release; use 'gb catalogue add {space_yaml} {name} "
            f"--uri {old_entry.get('uri', '<uri>')} --records <records> "
            f"--version <version>' to move it to a release"
        )
    old_version = str(old_entry.get("version") or "")
    old_commit = str(old_entry.get("commit") or "")
    old_uri = str(old_entry.get("uri") or "")
    channel = _uri_channel(old_uri)
    new_uri, new_digest = old_uri, ""
    if digest is not None and channel != "oci":
        _fail("--digest moves an OCI catalogue only")
    if channel == "pypi":
        if version is None:
            _fail("--version is required to update a pypi catalogue")
        new_uri = _pypi_uri(old_uri.partition("==")[0], version)
    elif channel == "oci":
        if digest is None or not _DIGEST_RE.fullmatch(digest):
            _fail(
                "--digest sha256:<64 lowercase hex> is required to update an oci catalogue"
            )
        new_uri = f"{old_uri.rpartition('@')[0]}@{digest}"
    if channel in ("pypi", "oci"):
        record, signer, new_digest = _bundle_release(new_uri, trusts, records)
        if version is not None and record.version != version:
            _fail(f"{new_uri} holds version {record.version}, not {version}")
    else:
        if not records:
            _fail("--records is required for a git catalogue")
        selected = _select_version(records, version)
        record, signer = _fetch_release(records, selected, trusts)
    # The key stays: the new release must be a release of the same catalogue
    # (and, when the entry pins one, the same source).  An entry keyed by its
    # source URI has no catalogue field: its key is checked as the source.
    old_name = str(old_entry.get("name") or "")
    alias_source = not old_entry.get("catalogue") and _is_source_uri(old_name)
    expected = str(
        old_entry.get("catalogue") or ("" if alias_source else old_name) or ""
    )
    record_source = record.source
    if record.catalogue == RESERVED_CATALOGUE_NAME:
        _fail(
            "the catalogue name "
            f"{RESERVED_CATALOGUE_NAME!r} is reserved for the Granite.build "
            "project"
        )
    if expected and record.catalogue != expected:
        _fail(
            f"the new release names catalogue {record.catalogue}, not "
            f"{expected}; catalogue {name!r} keeps its key: pin the other "
            "one under a new NAME with 'gb catalogue add'"
        )
    old_source = str(old_entry.get("source") or (old_name if alias_source else "") or "")
    if old_source and record_source != old_source:
        _fail(
            f"the new release names source {record_source or 'no source'}, "
            f"not {old_source}"
        )
    if (
        old_version == record.version
        and old_commit == record.commit
        and old_uri == new_uri
    ):
        click.echo(
            f"nothing to do: {name} is already at {record.version} ({record.commit})"
        )
        return
    old_record = None
    if old_version and old_version != record.version:
        if channel in ("pypi", "oci"):
            old_record, _signer, _digest = _bundle_release(old_uri, (), records)
        else:
            old_record = _fetch_old_record(records, old_version)
    new_entry = dict(old_entry)
    new_entry["uri"] = new_uri
    new_entry["version"] = record.version
    new_entry["commit"] = record.commit
    if not old_source and record_source:
        new_entry["source"] = record_source
    if new_digest:
        new_entry["digest"] = new_digest
    elif channel == "oci":
        new_entry.pop("digest", None)
    new_entries = list(entries)
    new_entries[index] = new_entry
    _validate_entries(new_entries, path)
    _write_space(
        path,
        _checked_space_text(
            path,
            text,
            _replace_catalogues(text, new_entries),
            "catalogues",
            new_entries,
        ),
    )
    click.echo(
        f"updated {name} {old_version or '(none)'} -> {record.version} "
        f"({record.commit}) {_verification_suffix(signer)}"
    )
    if old_record is not None:
        _print_step_changes(old_record, record)


def _read_space_with_mappings(path: Path) -> tuple[str, list[dict], dict]:
    """Read a space.yaml and its ``catalogues:`` and ``catalogue_mappings:`` entries.

    Args:
        path: The space.yaml path.

    Returns:
        ``(text, catalogue_entries, mappings)``; a missing file is empty with no
        entries.  The entries are plain dicts, so writing them back keeps every
        field.

    Exits with a one-line error when the file is unreadable or malformed.
    """
    import yaml

    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "", [], {}
    except (OSError, UnicodeDecodeError) as exc:
        _fail(f"cannot read {path}: {exc}")
    if sum(1 for line in text.splitlines() if _top_level_key(line) == "catalogues") > 1:
        _fail(f"{path}: more than one top-level catalogues: key; keep one")
    if sum(1 for line in text.splitlines() if _top_level_key(line) == "catalogue_mappings") > 1:
        _fail(f"{path}: more than one top-level catalogue_mappings: key; keep one")
    try:
        data = yaml.safe_load(text) if text.strip() else None
    except yaml.YAMLError as exc:
        _fail(f"{path}: invalid YAML: {exc}")
    if data is None:
        return text, [], {}
    if not isinstance(data, dict):
        _fail(f"{path}: expected a YAML mapping")
    raw_catalogues = data.get("catalogues")
    if raw_catalogues is None:
        catalogue_entries = []
    else:
        if not isinstance(raw_catalogues, list):
            _fail(f"{path}: catalogues must be a list")
        catalogue_entries = []
        for index, item in enumerate(raw_catalogues):
            if not isinstance(item, dict):
                _fail(f"{path}: catalogues[{index}] must be a mapping")
            catalogue_entries.append(dict(item))
    raw_mappings = data.get("catalogue_mappings")
    if raw_mappings is None:
        mappings = {}
    else:
        if not isinstance(raw_mappings, dict):
            _fail(f"{path}: catalogue_mappings must be a mapping")
        mappings = dict(raw_mappings)
    return text, catalogue_entries, mappings


def _replace_mappings(text: str, mappings: dict) -> str:
    """Replace the top-level ``catalogue_mappings:`` block, leaving every other line."""
    return _replace_top_level(text, "catalogue_mappings", _mappings_block(mappings))


def _validate_mappings(mappings: dict, path: Path) -> None:
    """Validate the new ``catalogue_mappings:`` dict.

    Args:
        mappings: The mappings to validate.
        path: The space.yaml, for the error message.

    Exits with a one-line error when a mapping is invalid.
    """
    for namespace, target in mappings.items():
        if not is_valid_namespace(namespace):
            _fail(f"{path}: invalid catalogue namespace {namespace!r}")
        if namespace == RESERVED_CATALOGUE_NAME:
            _fail(
                f"{path}: the namespace {RESERVED_CATALOGUE_NAME!r} is "
                "reserved for the Granite.build project"
            )
        if not is_valid_target(target):
            _fail(f"{path}: invalid mapping target {target!r}: a local key or a source uri")


def _check_target_in_space(target: str, catalogue_entries: list[dict], path: Path) -> None:
    """Check that a target names a catalogue in the space.

    A target is valid if it matches a catalogue's local key (name or catalogue
    field) or its source URI.  Exits with a one-line error otherwise.
    """
    for entry in catalogue_entries:
        key = entry.get("name") or entry.get("catalogue")
        if key and key == target:
            return
        source = entry.get("source")
        if source:
            try:
                from gbcommon.catalogue.source import canonical_source, same_source
                if same_source(canonical_source(entry["uri"]), target):
                    return
            except ValueError:
                pass
    # Not found as a local key or source - check if it's a URI (which is valid
    # even if not in the space yet; the server will validate at build time).
    if not _is_source_uri(target):
        _fail(
            f"{path}: mapping target {target!r} is not a catalogue key in this space "
            "or a source URI"
        )


@cli.command()
@click.argument("space_yaml", type=click.Path(dir_okay=False))
@click.argument("namespace")
@click.argument("target")
def map(space_yaml, namespace, target):
    """Add or update a namespace mapping in SPACE_YAML's ``catalogue_mappings:``.

    NS is the namespace to map; it must be a valid namespace and not 'gb'.
    TARGET is the catalogue key or source URI to map it to; it must be a key
    of a catalogue pinned in this space, or a valid source URI.
    """
    if not is_valid_namespace(namespace):
        _fail(f"invalid catalogue namespace {namespace!r}")
    if namespace == RESERVED_CATALOGUE_NAME:
        _fail(
            "the namespace "
            f"{RESERVED_CATALOGUE_NAME!r} is reserved for the Granite.build "
            "project"
        )
    if not is_valid_target(target):
        _fail(f"invalid mapping target {target!r}: a local key or a source uri")

    path = Path(space_yaml)
    text, catalogue_entries, mappings = _read_space_with_mappings(path)

    # Check target against space catalogues (or accept if it's a URI)
    _check_target_in_space(target, catalogue_entries, path)

    new_mappings = dict(mappings)
    new_mappings[namespace] = target
    _validate_mappings(new_mappings, path)

    new_text = _replace_mappings(text, new_mappings)
    _write_space(
        path,
        _checked_space_text(
            path,
            text,
            new_text,
            "catalogue_mappings",
            new_mappings,
        ),
    )
    click.echo(f"mapped {namespace} -> {target}")


@cli.command()
@click.argument("space_yaml", type=click.Path(dir_okay=False))
@click.argument("namespace")
def unmap(space_yaml, namespace):
    """Remove a namespace mapping from SPACE_YAML's ``catalogue_mappings:``.

    NS is the namespace to unmap; it must be present in the mappings.
    """
    if not is_valid_namespace(namespace):
        _fail(f"invalid catalogue namespace {namespace!r}")

    path = Path(space_yaml)
    text, catalogue_entries, mappings = _read_space_with_mappings(path)

    if namespace not in mappings:
        _fail(f"{path}: namespace {namespace!r} is not mapped")

    new_mappings = dict(mappings)
    del new_mappings[namespace]
    _validate_mappings(new_mappings, path)

    new_text = _replace_mappings(text, new_mappings)
    _write_space(
        path,
        _checked_space_text(
            path,
            text,
            new_text,
            "catalogue_mappings",
            new_mappings,
        ),
    )
    click.echo(f"unmapped {namespace}")
