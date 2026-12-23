# SPDX-License-Identifier: Apache-2.0

import json
import re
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
@click.option(
    "--image",
    metavar="REF",
    help="The step's image by digest, <reference>@sha256:<64 hex characters>. "
    "It is stored in the signed record and fills a template's ${IMAGE_REF}. "
    "Give it at most once.",
)
def release(repo_root, step_dir, key, out, source, image):
    """Build, sign and tag a release of the step at STEP_DIR.

    Runs the same checks as ``gb step check``, builds and signs the step
    release record at the HEAD commit, writes it to
    ``<out>/<step>/<version>.json`` and ``.sig``, and creates the local
    annotated tag ``<step>/v<version>`` (nothing is pushed).
    """
    from gbcommon.catalogue.release import ReleaseError
    from gbcommon.catalogue.signing import SignatureError, sign_blob
    from gbcommon.catalogue.steprelease import build_step_release_record
    from gbcommon.catalogue.steptemplate import IMAGE_REF_TOKEN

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
        record = build_step_release_record(
            repo,
            step_dir,
            commit,
            source=source,
            images=(image,) if image is not None else (),
        )
        private_pem = Path(key).read_bytes()
    except ReleaseError as exc:
        message = str(exc)
        if image is None and IMAGE_REF_TOKEN in message:
            message = f"{message}; pass --image <reference>@sha256:<64 hex characters>"
        _fail(message)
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


# ---------------------------------------------------------------------------
# Step scaffolding (offline, no gbserver needed)
# ---------------------------------------------------------------------------

# A step name is [a-z0-9][a-z0-9_-]* segments joined by "/"; `gb step init`
# scaffolds a two-segment <category>/<name> step, the shape a channel
# distributes (the same segment rule gbcommon.catalogue.definition applies).
_STEP_SEGMENT_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")

# The generated tree is modelled on the demo catalogue steps
# (demo/catalogue/repos): a definition.yaml next to a per-environment
# implementation directory holding the step.yaml and its bash_scripts/.
_DEFINITION_TEMPLATE = """\
# The written contract of __STEP__: its name, major number and version, the
# JSON Schema of its config, and the inputs and outputs it binds. The
# release tooling (gb step check, gb step release) reads it; the format is
# documented in docs/channels/README.md of the granite.build repository.
#
# A first release starts at major 1, version 1.0.0: a definition's major
# number must be 1 or greater, and the version's MAJOR part must equal it.
name: __STEP__
major: 1
version: 1.0.0
description: TODO describe what the step does.
config:
  type: object
  additionalProperties: false
  properties:
    # One example parameter. Replace it with the step's real parameters (or
    # remove it): every property needs a description, and its default is
    # applied when a build leaves the parameter unset.
    example:
      type: string
      default: example
      description: An example parameter.
inputs: {}
outputs: {}
"""

_STEP_YAML_TEMPLATE = """\
# The bash implementation of __STEP__: how the Bash environment
# (space://environments/bash) launches it. The contract it implements is
# the definition.yaml next to this directory.
name: __NAME__
version: v1
type: custom
implements: __STEP__@1
config: {}
# No named inputs yet: allow_unknown keeps a build free to bind some.
inputs:
  allow_unknown: true

environment_configs:
  Bash:
    launchers:
      __NAME__:
        type: nohup
        config:
          # The launcher runs this script from bash_scripts/__NAME__/ (the
          # directory name must match the name above).
          script_path: run.sh
        monitors:
          - log_monitor
    monitors:
      log_monitor:
        ref: space://monitors/bash
"""

_RUN_SH_TEMPLATE = r"""#!/bin/sh

# SPDX-License-Identifier: Apache-2.0

set -eu

# The launcher runs steps with a PATH-less environment and passes its own
# Python directory; put it first so python3 is the launcher's (>= 3.11).
export PATH="${LLMB_BASH_PYTHON_DIR:+$LLMB_BASH_PYTHON_DIR:}/usr/local/bin:/usr/bin:/bin"

# Every parameter of the step's config (definition.yaml) reaches the script
# as GB_CONFIG_<UPPERCASED_PARAMETER>; default each one here, in the script.
example=${GB_CONFIG_EXAMPLE:-example}

echo "$example"

# Write outputs under $GB_BASH_OUTPUT_DIR and register each one (as declared
# in the definition's outputs) with a line the monitor parses:
#
#   output_dir=${GB_BASH_OUTPUT_DIR:-.}/results
#   mkdir -p "$output_dir"
#   echo "GB_ARTIFACT_ID:results GB_ARTIFACT_PATH:$output_dir"
"""

# No secret is written to the workflow: the private key that signs the
# release record is read from the repository's GB_STEP_RELEASE_KEY secret.
_WORKFLOW_TEMPLATE = r"""# Releases __STEP__ with gb's offline release tooling: it runs when a v*
# marker tag is pushed or on manual dispatch (the "Run workflow" button),
# checks the step, builds and signs the release record, pushes the release
# tag the release creates and uploads the record as an artifact.
#
# The trigger is deliberately the plain v* form, never the release tags
# themselves: gb step release creates <step>/v<version> tags (for __STEP__,
# __STEP__/v1.2.3), and a run on one of those would fail gb step check
# with "tag already exists" (the check requires the release tag not to
# exist yet). Bump the step's version, push a marker tag (v1, v2, ...),
# and this workflow releases it.
#
# The private key that signs the record is never written to this file: it is
# read from the repository's GB_STEP_RELEASE_KEY secret (an ECDSA P-256 key
# in PKCS#8 PEM form).
name: step-release

on:
  push:
    tags:
      - "v*"
  workflow_dispatch:

permissions:
  contents: write

jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          # The release reads the step's previous release tags.
          fetch-depth: 0
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - name: Install gb
        # Pin this to the version the repository targets.
        run: pip install granite.build
      - name: Check
        run: gb step check "$GITHUB_WORKSPACE" "__STEP__"
      - name: Release
        env:
          GB_STEP_RELEASE_KEY: ${{ secrets.GB_STEP_RELEASE_KEY }}
        run: |
          set -eu
          key="$(mktemp)"
          trap 'rm -f "$key"' EXIT
          printf '%s\n' "$GB_STEP_RELEASE_KEY" >"$key"
          gb step release "$GITHUB_WORKSPACE" "__STEP__" \
            --key "$key" --out step-records
      - name: Push the release tag
        run: git push origin --tags
      - uses: actions/upload-artifact@v4
        with:
          name: step-records
          path: step-records/
"""


def _render_scaffold(template: str, step: str, name: str) -> str:
    """Fill a scaffold template's ``__STEP__`` and ``__NAME__`` tokens.

    Args:
        template: The template text.
        step: The full step name, ``<category>/<name>``.
        name: The step's last segment, the implementation name.

    Returns:
        The rendered text.
    """
    return template.replace("__STEP__", step).replace("__NAME__", name)


@cli.command()
@click.argument("step_name", metavar="<category>/<name>")
@click.option(
    "--dir",
    "directory",
    type=click.Path(file_okay=False),
    default=".",
    help="The directory to create the step under; the step lands in "
    "<dir>/<category>/<name>. Defaults to the current directory.",
)
@click.option(
    "--with-workflow",
    is_flag=True,
    default=False,
    help="Also write .github/workflows/step-release.yml, a GitHub Actions "
    "workflow that runs gb step check and gb step release when a v* marker "
    "tag is pushed (never the <step>/v<version> release tags the release "
    "itself creates) and on manual dispatch.",
)
def init(step_name, directory, with_workflow):
    """Scaffold a new step at <category>/<name>, ready to release.

    Writes the step's contract (definition.yaml, at version 1.0.0) and a
    bash implementation (bash/step.yaml and bash/bash_scripts/<name>/run.sh),
    modelled on the demo catalogue steps. Nothing that already exists is
    overwritten. This command runs without a gbserver.
    """
    import yaml

    from gbcommon.catalogue.definition import parse_definition

    category, _, name = step_name.partition("/")
    if (
        not category
        or not name
        or "/" in name
        or not _STEP_SEGMENT_RE.fullmatch(category)
        or not _STEP_SEGMENT_RE.fullmatch(name)
    ):
        _fail(
            f"step name must be <category>/<name>, '/'-joined segments of "
            f"[a-z0-9][a-z0-9_-]*: {step_name!r}"
        )
    step = f"{category}/{name}"
    step_dir = Path(directory) / category / name
    if step_dir.exists():
        _fail(f"{step_dir} already exists; gb step init does not overwrite")
    workflow_path = Path(directory) / ".github" / "workflows" / "step-release.yml"
    if with_workflow and workflow_path.exists():
        _fail(f"{workflow_path} already exists; gb step init does not overwrite")

    definition = _render_scaffold(_DEFINITION_TEMPLATE, step, name)
    # The generated contract must satisfy the definition format the release
    # tooling applies (the same parse `gb step check` runs) before it is
    # written anywhere.
    parse_definition(yaml.safe_load(definition), source="<generated definition>")

    # (path, text, mode): the launcher refuses to run a script that is not
    # executable, so run.sh is written with the execute bit set.
    files = [
        (step_dir / "definition.yaml", definition, 0o644),
        (
            step_dir / "bash" / "step.yaml",
            _render_scaffold(_STEP_YAML_TEMPLATE, step, name),
            0o644,
        ),
        (
            step_dir / "bash" / "bash_scripts" / name / "run.sh",
            _render_scaffold(_RUN_SH_TEMPLATE, step, name),
            0o755,
        ),
    ]
    if with_workflow:
        files.append(
            (
                workflow_path,
                _render_scaffold(_WORKFLOW_TEMPLATE, step, name),
                0o644,
            )
        )

    for path, text, mode in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(mode)
        click.echo(f"wrote {path}")
    click.echo(
        f"next: edit the step, commit it, then run "
        f"gb step check <repo-root> {step}"
    )
