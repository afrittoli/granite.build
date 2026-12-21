# SPDX-License-Identifier: Apache-2.0

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, NoReturn

import click
from tabulate import tabulate
from tqdm import tqdm

from gbcli.client.client import GBClient
from gbcli.commands.command_auth import str_exc_chain
from gbcli.commands.common_options import (
    common_options,
    enforce_version_check,
    reject_standalone,
)
from gbcli.utils.gbconstants import (
    CLIPBOARD_CHAR,
    PROJECT_NAME,
    STEP_DESCRIBE_HEADERS,
    STEP_LIST_HEADERS,
)
from gbcli.utils.gbcredentials import get_user_token
from gbcli.utils.utils import render_plain, render_pretty, step_uri_notation


@click.group("step")
def cli():
    """Work with steps.

    The server-backed subcommands (list, describe) are guarded against
    standalone mode individually: the offline release subcommands (check,
    release) must run without a gbserver.
    """


@cli.command()
@click.pass_context
@reject_standalone
@click.option("--space", help="Space name.")
@click.option("--step-repo", help="Step GitHub repository URL.")
@click.option(
    "--format",
    default="plain",
    type=click.Choice(["plain", "pretty", "json"], case_sensitive=True),
    help=f"Output format: plain (default, borderless), pretty (bordered), json",
)
@common_options
def list(
    ctx, space: str, step_repo: str, format: str, skip_version_check: bool, quiet: bool
):
    """List all available build definition steps"""
    enforce_version_check(ctx, skip_version_check)

    if format == "json":
        quiet = True

    if step_repo and space:
        click.echo(
            f"❌ Error: --step-repo and --space were provided. Only one can be provided.",
            err=True,
        )
        ctx.exit(1)  # Exit with a non-zero status

    if not quiet:
        click.echo(f"{CLIPBOARD_CHAR}{PROJECT_NAME} list steps")

    step_client = GBClient.Step(get_user_token())

    try:
        steps = []

        if quiet:
            steps = step_client.list_steps(step_repo, space, callback=None)
        else:
            with tqdm(
                total=100,
                miniters=1,
                desc=f"📝 Listing steps",
                bar_format="{desc} [{bar}] {percentage:3.0f}% {postfix}",
                ascii="-#",
                leave=False,
            ) as progress_bar:

                def update_bar(callback_event: str, callback_args: Dict):
                    steps = callback_args.get("steps", 0)
                    match callback_event:
                        case "fetching_spaces":
                            progress_bar.set_description(
                                f"📝 Fetching available spaces..."
                            )
                            progress_bar.update(n=steps)
                        case "done_fetching_spaces":
                            progress_bar.update(n=steps)
                            time.sleep(0.1)
                            progress_bar.write(f"📝 Obtained available spaces.")
                        case "listing_steps":
                            progress_bar.reset(total=100)
                            callback_steps_repo = callback_args.get("steps_repo", "")
                            listing_steps_description = (
                                f"📝 Listing steps for space {callback_args.get('space', '')} ({'/'.join(callback_steps_repo.split('/')[-2:])})"
                                if not step_repo
                                else f"📝 Listing steps from {'/'.join(callback_steps_repo.split('/')[-2:])} repository"
                            )
                            progress_bar.set_description(listing_steps_description)
                            progress_bar.update(n=steps)
                        case "listed_steps":
                            progress_bar.update(n=steps)
                            callback_steps_repo = callback_args.get("steps_repo", "")
                            listed_steps_output = (
                                f"📝 Listing steps for space {callback_args.get('space', '')} ({'/'.join(callback_steps_repo.split('/')[-2:])}):"
                                if not step_repo
                                else f"📝 Listing steps from {'/'.join(callback_steps_repo.split('/')[-2:])} repository:"
                            )
                            progress_bar.write(listed_steps_output)
                        case "error":
                            reason = callback_args.get("reason", "")
                            click.echo(
                                f"\n❌ Steps can't be retrieved at this moment... Reason: {reason}",
                                err=True,
                            )
                            sys.exit(1)  # Exit with a non-zero status
                        case _:
                            pass

                steps = step_client.list_steps(step_repo, space, callback=update_bar)

        if len(steps) > 0:
            steps_table = [
                [
                    s["step_name"],
                    s["description"],
                    step_uri_notation(s["step_name"]),
                ]
                for s in steps
            ]

            if format == "plain":
                steps_output = render_plain(steps_table, STEP_LIST_HEADERS)
                click.echo(steps_output)
            elif format == "pretty":
                render_pretty(
                    steps_table,
                    STEP_LIST_HEADERS,
                    title="Steps",
                    fold_columns=["DESCRIPTION", "URI"],
                )
            else:
                steps_output = json.dumps(steps)
                click.echo(steps_output)

    except Exception as e:
        click.echo(str_exc_chain(e), err=True)
        ctx.exit(1)  # Exit with a non-zero status


@cli.command()
@click.pass_context
@reject_standalone
@click.argument("step_name", required=True)
@click.option("--space", help="Space name.")
@click.option("--step-repo", help="Step GitHub repository URL.")
@click.option(
    "--format",
    default="plain",
    type=click.Choice(["plain", "json"], case_sensitive=True),
    help=f"Output format: plain (default), json",
)
@common_options
def describe(
    ctx,
    step_name: str,
    space: str,
    step_repo: str,
    format: str,
    skip_version_check: bool,
    quiet: bool,
):
    """Show step contents"""
    enforce_version_check(ctx, skip_version_check)

    if format == "json":
        quiet = True

    if step_repo and space:
        click.echo(
            f"❌ Error: --step-repo and --space were provided. Only one can be provided.",
            err=True,
        )
        ctx.exit(1)  # Exit with a non-zero status

    if not quiet:
        click.echo(f"{CLIPBOARD_CHAR}{PROJECT_NAME} step describe")

    step_client = GBClient.Step(get_user_token())

    def parse_step_config_output(config: dict) -> str:
        config_str = ""
        for key in config.keys():
            if isinstance(config[key], dict):
                for inner_key in config[key].keys():
                    config_str = (
                        config_str + f"{key}.{inner_key}: {config[key][inner_key]}\n"
                    )
            else:
                config_str = config_str + f"{key}: {config[key]}\n"
            if "echo" in config_str:
                config_str = config_str.replace(";", ";\n")
        return config_str.replace("\\", "")

    def parse_event_config_output(event_config: dict) -> str:
        config_str = ""
        for key in event_config.keys():
            if isinstance(event_config[key], List):
                config_str = config_str + "\n"
                for inner_property in event_config[key]:
                    config_str = (
                        config_str
                        + f"{key}.{parse_step_config_output(inner_property)}\n"
                    )
            else:
                config_str = config_str + parse_step_config_output(
                    {key: event_config[key]}
                )
        return config_str

    # Config keys whose values are lists of event-parsing rules — rendered with
    # the event-config formatter rather than the generic config renderer.
    _EVENT_CONFIG_KEYS = ("event_configs", "extra_event_configs")

    def monitor_rows(prefix: str, mon: dict) -> List[List[str]]:
        """Describe-table rows for one monitor entry (``[label, value]`` pairs).

        Renders whatever fields ``service_step.parse_monitor`` put on the monitor
        dict — ``parse_monitor`` is the single owner of the monitor field shape
        (``ref`` / ``type`` when set, always ``config``), so this stays in sync
        with it without re-listing those fields. The only monitor-specific
        knowledge here is presentation: event-rule lists (``event_configs`` /
        ``extra_event_configs``) use the event-config formatter, while other config
        (e.g. ``poll_interval_seconds``, ``log_retrieval``) uses the generic config
        renderer.

        Note: describe fetches a single ``step.yaml`` without a resolved space, so
        it renders the monitor **as authored** — it deliberately does not follow a
        ``ref`` into the library to resolve it (no space context here).
        """
        rows: List[List[str]] = []
        for key, value in mon.items():
            if key != "config":
                rows.append([f"{prefix}.{key}", value])  # ref / type / future scalars
                continue
            config = value or {}
            scalar_config = {
                k: v for k, v in config.items() if k not in _EVENT_CONFIG_KEYS
            }
            if scalar_config:
                rows.append(
                    [f"{prefix}.config", parse_step_config_output(scalar_config)]
                )
            for ec_key in _EVENT_CONFIG_KEYS:
                ecs = config.get(ec_key, [])
                if ecs:
                    rows.append(
                        [
                            f"{prefix}.config.{ec_key}",
                            "\n".join(parse_event_config_output(ec) for ec in ecs),
                        ]
                    )
        return rows

    try:
        if quiet:
            step_content = step_client.describe_step(
                step_name, step_repo, space, callback=None
            )
        else:
            with tqdm(
                total=100,
                miniters=1,
                desc=f"📝 Describing step",
                bar_format="{desc} [{bar}] {percentage:3.0f}% {postfix}",
                ascii="-#",
                leave=False,
            ) as progress_bar:

                def update_bar(callback_event: str, callback_args: Dict):
                    steps = callback_args.get("steps", 0)
                    match callback_event:
                        case "processing_step_content":
                            progress_bar.set_description(
                                f"📝 Fetching step from {callback_args.get('steps_repo', '')}"
                            )
                        case "processed_step_content":
                            progress_bar.write(
                                f"📝 Listing {step_name} contents from {callback_args.get('steps_repo', '')}:"
                            )
                        case "error":
                            reason = callback_args.get("reason", "")
                            click.echo(
                                f"\n❌ {step_name} contents can't be retrieved at this moment... Reason: {reason}",
                                err=True,
                            )
                            sys.exit(1)  # Exit with a non-zero status
                        case _:
                            pass

                    progress_bar.update(n=steps)

                    return

                step_content = step_client.describe_step(
                    step_name, step_repo, space, callback=update_bar
                )

        if step_content:
            if format == "plain":
                parsed_configs = []
                for config in step_content["config"]:
                    for c in config:
                        if isinstance(config[c], dict):
                            parsed_configs.append(
                                [c, parse_step_config_output(config[c])]
                            )
                        else:
                            parsed_configs.append([c, config[c]])

                config_output = tabulate(
                    parsed_configs,
                    STEP_DESCRIBE_HEADERS,
                    tablefmt="plain",
                )

                parsed_env_configs = []
                for env_config in step_content["environment_configs"]:
                    env_config_name = next(iter(env_config))
                    launchers = env_config[env_config_name].get("launchers", [])
                    monitors = env_config[env_config_name].get("monitors", [])
                    for index, launcher in enumerate(launchers):
                        for l in launcher:
                            parsed_env_configs.append(
                                [
                                    f"{env_config_name}.launchers.{l}",
                                    parse_step_config_output(launchers[index][l]),
                                ]
                            )
                    for index, monitor in enumerate(monitors):
                        for m in monitor:
                            parsed_env_configs.extend(
                                monitor_rows(
                                    f"{env_config_name}.monitors.{m}",
                                    monitors[index][m],
                                )
                            )

                env_config_output = tabulate(
                    parsed_env_configs,
                    STEP_DESCRIBE_HEADERS,
                    tablefmt="plain",
                )

                describe_output = (
                    f"Name: {step_content['name']}\n"
                    + f"Type: {step_content['type']}\n"
                    + f"URI: {step_uri_notation(step_content['name'])}\n"
                    + (
                        ("\n*️⃣  Configs\n" + config_output + "\n")
                        if len(step_content["config"]) > 0
                        else ""
                    )
                    + (
                        ("\n*️⃣  Environment Configs\n" + env_config_output + "\n")
                        if len(step_content["environment_configs"]) > 0
                        else ""
                    )
                    + (
                        ("\n*️⃣  Documentation\n" + step_content["readme"] + "\n")
                        if len(step_content["readme"]) > 0
                        else ""
                    )
                )
            else:
                describe_output = json.dumps(step_content)

            click.echo(describe_output)

    except Exception as e:
        click.echo(str_exc_chain(e), err=True)
        ctx.exit(1)  # Exit with a non-zero status


# @cli.command()
# @click.pass_context
# def add(ctx):
#     """Create a step from existing script. Sets up a new launcher to use. Adds to the step registry for this space."""
#     click.echo("This command is not yet available.")
#     ctx.exit(1)


# ---------------------------------------------------------------------------
# Offline step release commands (no gbserver needed)
# ---------------------------------------------------------------------------


def _fail(message: str) -> NoReturn:
    """Print a one-line error to stderr and exit 1."""
    click.echo(f"error: {' '.join(str(message).split())}", err=True)
    sys.exit(1)


def _git(repo: Path, *args: str) -> str:
    """Run git in ``repo``; return its stdout, exiting on failure.

    Args:
        repo: The git repository to run in.
        *args: The git arguments.

    Exits with a one-line error when git fails.
    """
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        detail = done.stderr.strip() or done.stdout.strip() or "(no output)"
        _fail(f"git {' '.join(args)} in {repo} failed: {detail}")
    return done.stdout.strip()


def _previous_release(
    repo: Path, step: str, step_dir: str
) -> "tuple[str, object] | None":
    """The highest previous release of ``step`` in ``repo``.

    Args:
        repo: The git repository.
        step: The step name.
        step_dir: The step's directory, where the tagged definition is read.

    Returns:
        ``(version, StepDefinition)`` of the highest ``<step>/v*`` tag, or
        None when the step has no release yet.  The definition is read from
        the tag's tree.

    Exits with a one-line error when git fails or the tagged tree holds no
        single definition for the step.
    """
    from gbcommon.catalogue.steprelease import parse_tag

    listing = _git(repo, "tag", "--list", f"{step}/v*")
    best_tag = ""
    best_version = ""
    for tag in listing.splitlines():
        parsed = parse_tag(tag)
        if parsed and parsed[0] == step:
            version = parsed[1]
            if not best_version or _version_key(version) > _version_key(best_version):
                best_version, best_tag = version, tag
    if not best_tag:
        return None
    return best_version, _definition_at(repo, best_tag, step_dir)


def _version_key(version: str) -> "tuple[int, int, int]":
    """The numeric parts of a semver version (errors exit the CLI)."""
    from gbcommon.catalogue.steprelease import parse_version

    try:
        return parse_version(version)
    except ValueError as exc:
        _fail(str(exc))


def _definition_at(repo: Path, tag: str, step_dir: str) -> object:
    """Load a step's definition from a tagged tree.

    Args:
        repo: The git repository.
        tag: The release tag to read from.
        step_dir: Where to look for the definition in the tagged tree.

    Exits with a one-line error when the tag holds no single definition.
    """
    from gbcommon.catalogue.release import ReleaseError
    from gbcommon.catalogue.steprelease import definition_from_yaml

    listing = [
        line
        for line in _git(
            repo, "ls-tree", "-r", "--name-only", tag, "--", f":(literal){step_dir}"
        ).splitlines()
        if line
    ]
    candidates = sorted(
        line
        for line in listing
        if line == f"{step_dir}/definition.yaml"
        or (line.startswith(f"{step_dir}/definitions/") and line.endswith(".yaml"))
    )
    if not candidates:
        _fail(f"no definition found under {step_dir!r} at {tag}")
    if len(candidates) > 1:
        _fail(
            f"{tag} holds more than one definition under {step_dir!r}: "
            + ", ".join(candidates)
        )
    path = candidates[0]
    text = _git(repo, "show", f"{tag}:{path}")
    try:
        return definition_from_yaml(text, f"{tag}:{path}")
    except ReleaseError as exc:
        _fail(str(exc))


def _run_check(repo: Path, step_dir: str) -> "tuple[object, str, str]":
    """Check that the step at ``step_dir`` is ready to release.

    Loads the definition, requires its version, refuses an existing tag for
    it, and checks the version bump against the highest previous release of
    the step.

    Returns:
        ``(definition, previous_version, tag)``; ``previous_version`` is ""
        for a first release.

    Exits with a one-line error when any check fails.
    """
    from gbcommon.catalogue.contractdiff import diff_definitions
    from gbcommon.catalogue.release import ReleaseError
    from gbcommon.catalogue.steprelease import (
        check_bump,
        load_step_definition,
        required_bump,
        tag_for,
    )

    try:
        definition = load_step_definition(repo, step_dir)
    except ReleaseError as exc:
        _fail(str(exc))
    if definition.version is None:
        _fail(
            f"step {definition.ref} carries no version; a step release needs "
            "a version in its definition"
        )
    tag = tag_for(definition.name, definition.version)
    if _git(repo, "tag", "--list", tag):
        _fail(f"tag {tag} already exists")
    previous = _previous_release(repo, definition.name, step_dir)
    previous_version = ""
    if previous is not None:
        previous_version, old_definition = previous
        try:
            required = required_bump(old_definition, definition)
        except ValueError as exc:
            _fail(str(exc))
        # diff_definitions only compares within a major; a change of the
        # major field is itself the major bump required_bump classified.
        changes = (
            diff_definitions(old_definition, definition)
            if old_definition.major == definition.major
            else None
        )
        try:
            check_bump(previous_version, definition.version, required, changes)
        except ReleaseError as exc:
            _fail(str(exc))
    return definition, previous_version, tag


@cli.command()
@click.argument("repo_root", type=click.Path(file_okay=False))
@click.argument("step_dir")
def check(repo_root, step_dir):
    """Check that the step at STEP_DIR is ready to release.

    Loads the step's definition, finds the highest previous release tag of
    the step in the local git repo, checks the version bump the contract
    change requires, and that the release tag does not exist yet.
    """
    definition, previous_version, tag = _run_check(Path(repo_root), step_dir)
    if previous_version:
        click.echo(
            f"previous release {definition.name} {previous_version}; "
            f"this release {definition.version} ({tag})"
        )
    else:
        click.echo(f"first release of {definition.name} {definition.version} ({tag})")
    click.echo(f"ok {definition.ref} at {step_dir}")


@cli.command()
@click.argument("repo_root", type=click.Path(file_okay=False))
@click.argument("step_dir")
@click.option(
    "--key",
    required=True,
    type=click.Path(dir_okay=False),
    help="The PEM private key to sign the step release record with.",
)
@click.option(
    "--out",
    required=True,
    type=click.Path(file_okay=False),
    help="Directory to write the step release record and signature into.",
)
@click.option(
    "--source",
    help="The git URI of the repo the release is cut from; defaults to the "
    "origin remote. Stored canonical in the signed record.",
)
def release(repo_root, step_dir, key, out, source):
    """Build, sign and tag a release of the step at STEP_DIR.

    Runs the same checks as ``gb step check``, builds and signs the step
    release record at the HEAD commit, writes it to
    ``<out>/<step>/<version>.json`` and ``.sig``, and creates the local
    annotated tag ``<step>/v<version>`` (nothing is pushed).
    """
    from gbcommon.catalogue.release import ReleaseError
    from gbcommon.catalogue.signing import SignatureError, sign_blob
    from gbcommon.catalogue.steprelease import build_step_release_record

    repo = Path(repo_root)
    definition, _previous_version, tag = _run_check(repo, step_dir)
    # The release record names HEAD but hashes the step tree and every
    # declared shared file from the working tree, so the dirty check must
    # cover them all: a modified shared file would be signed as content of
    # a commit that does not hold it.  Every pathspec is literal, so a step
    # dir git would otherwise read as pathspec magic cannot retarget the
    # check at another path.
    dirty_paths = [f":(literal){step_dir}"] + [
        f":(literal){shared}" for shared in definition.shared_files
    ]
    dirty = _git(repo, "status", "--porcelain", "--", *dirty_paths)
    if dirty:
        _fail(
            f"the working tree is dirty for {step_dir} or its shared files: "
            f"{dirty.splitlines()[0]}"
        )
    commit = _git(repo, "rev-parse", "HEAD")
    if not source:
        if "origin" not in _git(repo, "remote").split():
            _fail("no --source given and the repo has no origin remote")
        source = _git(repo, "remote", "get-url", "origin")
    try:
        record = build_step_release_record(repo, step_dir, commit, source=source)
        private_pem = Path(key).read_bytes()
    except ReleaseError as exc:
        _fail(str(exc))
    except OSError as exc:
        _fail(f"cannot read private key: {exc}")
    record_path = Path(out) / record.step / f"{record.version}.json"
    signature_path = record_path.with_suffix(".sig")
    if record_path.exists():
        _fail(f"{record_path} already exists")
    record_bytes = record.to_canonical_json()
    try:
        signature = sign_blob(record_bytes, private_pem)
    except SignatureError as exc:
        _fail(str(exc))
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.write_bytes(record_bytes)
    signature_path.write_text(signature + "\n", encoding="ascii")
    _git(repo, "tag", "-a", tag, "-m", f"step release {record.step} {record.version}")
    click.echo(str(record_path))
    click.echo(str(signature_path))
    click.echo(f"tagged {tag} at {commit}")
    click.echo(f"source {record.source}")
    click.echo(f"content hash {record.content_hash}")


# ---------------------------------------------------------------------------
# Offline step distribution commands (no gbserver needed)
# ---------------------------------------------------------------------------


def _read_record_and_signature(record: str, signature: str) -> "tuple[bytes, str]":
    """Read a release record and its signature file, exiting on any error.

    Returns:
        ``(record bytes, base64 signature)``.
    """
    try:
        record_bytes = Path(record).read_bytes()
        signature_bytes = Path(signature).read_bytes()
    except OSError as exc:
        _fail(f"cannot read release record or signature: {exc}")
    if not signature_bytes.strip():
        _fail(f"signature file is empty: {signature}")
    try:
        return record_bytes, signature_bytes.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        _fail(f"signature file is not valid text: {exc}")


@cli.command()
@click.argument("repo_root", type=click.Path(file_okay=False))
@click.argument("step_dir")
@click.option(
    "--record",
    required=True,
    type=click.Path(dir_okay=False),
    help="The step release record JSON file, as written by gb step release.",
)
@click.option(
    "--signature",
    required=True,
    type=click.Path(dir_okay=False),
    help="The base64 signature file for the record.",
)
@click.option(
    "--channel",
    required=True,
    help="The channel the release is distributed through; with the step's "
    "path it names the wheel (<channel>-<step-path-with-dashes>).",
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
    help="Build a wheel carrying the step tree and its release record.",
)
@click.option(
    "--oci/--no-oci",
    default=True,
    help="Build an OCI image layout carrying the step tree and its release "
    "record.",
)
def package(repo_root, step_dir, record, signature, channel, out, wheel, oci):
    """Build release artifacts (wheel, OCI layout) of the step at STEP_DIR.

    Verifies the working tree against the signed release record first (the
    step directory and the shared files its definition declares must hash to
    the record's content hash), then builds a wheel and/or an OCI image
    layout carrying that tree, the record and its signature.  Nothing is
    executed or imported from the tree; the artifacts are transport only.
    """
    from gbcommon.catalogue.distribution import (
        DistributionError,
        build_step_oci_layout,
        build_step_wheel,
    )
    from gbcommon.catalogue.release import ReleaseError
    from gbcommon.catalogue.steprelease import StepReleaseRecord, verify_step_tree

    if not wheel and not oci:
        _fail("nothing to build: pass --wheel and/or --oci")
    record_bytes, signature_b64 = _read_record_and_signature(record, signature)
    try:
        parsed = StepReleaseRecord.from_json(record_bytes)
        verify_step_tree(Path(repo_root), parsed)
        wheel_path = layout_path = None
        if wheel:
            wheel_path = build_step_wheel(
                Path(repo_root), record_bytes, signature_b64, channel, Path(out)
            )
        if oci:
            layout_path = build_step_oci_layout(
                Path(repo_root), record_bytes, signature_b64, channel, Path(out)
            )
    except (DistributionError, ReleaseError, OSError) as exc:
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
    help="The repository path, e.g. acme/eval-score.",
)
@click.option(
    "--tag",
    required=True,
    help="The tag to create or update; a channel's distributions name it as "
    "the release's version.",
)
def push_oci(layout, registry, repository, tag):
    """Push an OCI image layout to a registry."""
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
