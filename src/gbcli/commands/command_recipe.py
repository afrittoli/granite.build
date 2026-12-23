# SPDX-License-Identifier: Apache-2.0

"""``gb recipe`` commands.

``gb recipe lock`` asks the server to resolve every channel step a recipe
uses and writes/updates the recipe's lock file
(``<recipe-name>.lock.yaml``, see ``gbcommon.catalogue.lockfile``).  The
recipe's ``recipe.yaml`` and its lock file travel with the build archive,
so a build of the recipe resolves its channel steps through the lock.  The
gbserver and lockfile imports are deliberately inside the command function
so they never add to ``gb``'s startup cost.
"""

import sys
from pathlib import Path
from typing import Dict, NoReturn

import click


def _fail(message) -> NoReturn:
    """Print a one-line error to stderr and exit 1."""
    click.echo(f"error: {' '.join(str(message).split())}", err=True)
    sys.exit(1)


def _read_recipe(recipe_dir: Path) -> dict:
    """The parsed ``recipe.yaml`` of ``recipe_dir``, validated.

    Fails the command when the file is missing or malformed.  The CLI knows
    no server, so the channel steps are not resolved here.
    """
    import yaml

    from gbserver.catalogue import CatalogueError, parse_recipe
    from gbserver.catalogue.recipe import RECIPE_FILE

    path = recipe_dir / RECIPE_FILE
    if not path.is_file():
        _fail(f"{path} does not exist; a recipe directory holds a recipe.yaml")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        recipe = parse_recipe(raw)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, CatalogueError) as exc:
        _fail(exc)
    return recipe


def _read_lock(recipe_dir: Path, recipe_name: str):
    """The recipe's existing lock file, or an empty one.

    Fails the command when the file is malformed.
    """
    import yaml

    from gbcommon.catalogue.lockfile import LockError, LockFile, parse_lock
    from gbserver.catalogue.recipe import lock_file_name

    path = recipe_dir / lock_file_name(recipe_name)
    if not path.is_file():
        return LockFile()
    try:
        return parse_lock(
            yaml.safe_load(path.read_text(encoding="utf-8")), source=path.name
        )
    except (OSError, UnicodeDecodeError, yaml.YAMLError, LockError) as exc:
        _fail(f"cannot read {path}: {exc}")


def _resolve_steps(token: str, space: str, recipe) -> dict:
    """Ask the server to resolve the recipe's channel steps; the hits by ref."""
    from requests.exceptions import ConnectionError

    from gbcli.utils.context import server_url
    from gbcli.utils.gbserver import gbserver_error_reason, recipe_lock_resolve
    from gbcli.utils.gbserver_errors import GBServerHTTPError

    try:
        result = recipe_lock_resolve(
            token, space, recipe.name, dict(recipe.requirements)
        )
    except GBServerHTTPError as exc:
        _fail(
            f"cannot resolve the channel steps of recipe {recipe.name!r} in "
            f"space {space!r}: {gbserver_error_reason(exc.status_code, exc.detail)}"
        )
    except ConnectionError:
        _fail(
            f"cannot resolve the channel steps of recipe {recipe.name!r} in "
            f"space {space!r}: cannot connect to gbserver at {server_url()}"
        )
    return result["steps"] or {}


def _hits(resolved: Dict[str, dict]):
    """The resolved steps as lock hits, for :func:`gbcommon.catalogue.lockfile.update`."""
    from gbcommon.catalogue.lockfile import LockHit

    return [
        LockHit(
            ref=ref,
            version=step["version"],
            commit=step["commit"],
            content_hash=step["content_hash"],
            repository=step["repository"],
        )
        for ref, step in sorted(resolved.items())
    ]


def _check_lock_entries(recipe, lock, check: bool):
    """Refuse lock entries the recipe's ``steps:`` does not admit.

    With ``check``, an entry for a reference the recipe's ``steps:`` does
    not name, or a version outside its requirement, is refused: the lock
    file is not written.  Without it the command has already dropped the
    entries the recipe no longer names and re-resolves the rest.
    """
    from gbserver.catalogue import CatalogueError, check_recipe_lock

    try:
        check_recipe_lock(recipe, lock, ranges=check)
    except CatalogueError as exc:
        _fail(exc)


def _drop_stale_entries(recipe, lock):
    """The lock without entries the recipe's ``steps:`` does not name.

    Write mode repairs a stale lock instead of refusing it: each dropped
    reference is printed, and the server would refuse the entry when the
    build runs.  ``--check`` keeps the refusal (see
    :func:`_check_lock_entries`).
    """
    stale = sorted(set(lock.steps) - set(recipe.requirements))
    if not stale:
        return lock
    from gbcommon.catalogue.lockfile import LockFile

    for ref in stale:
        click.echo(
            f"dropped {ref} from the lock: the recipe's steps: no longer names it"
        )
    return LockFile(
        version=lock.version,
        steps={ref: entry for ref, entry in lock.steps.items() if ref not in stale},
    )


@click.group("recipe")
def cli():
    """Recipe commands."""


@cli.command()
@click.argument(
    "recipe_dir", type=click.Path(file_okay=False, exists=True, readable=True)
)
@click.option(
    "--space",
    required=True,
    help="The space whose channels resolve the recipe's steps.",
)
@click.option(
    "--check",
    is_flag=True,
    help="Do not write anything; exit 1 when the lock file would change.",
)
def lock(recipe_dir, space, check):
    """Resolve RECIPE_DIR's channel steps and write its lock file.

    Asks the server to resolve every channel step the recipe's ``steps:``
    requirements name, in SPACE, then writes/updates
    ``<recipe-name>.lock.yaml`` next to the recipe.  With ``--check``,
    nothing is written and the exit code is 1 when the lock file would
    change, including an entry the recipe's ``steps:`` does not name or a
    version outside its requirement.  In write mode such a stale entry is
    dropped (and printed) before the remaining references are re-resolved.
    """
    from gbcli.utils.gbcredentials import get_user_token

    recipe_dir = Path(recipe_dir)
    recipe = _read_recipe(recipe_dir)
    if not recipe.requirements:
        click.echo(f"recipe {recipe.name} uses no channel steps; nothing to lock")
        return

    lock = _read_lock(recipe_dir, recipe.name)
    if check:
        _check_lock_entries(recipe, lock, True)
    else:
        lock = _drop_stale_entries(recipe, lock)
    resolved = _resolve_steps(get_user_token(), space, recipe)
    if set(resolved) != set(recipe.requirements):
        _fail(
            f"the server resolved {sorted(resolved)}, not the recipe's "
            f"{sorted(recipe.requirements)}"
        )

    from gbcommon.catalogue.lockfile import LockError, dump_lock, update
    from gbserver.catalogue.recipe import lock_file_name

    try:
        fresh = update(lock, _hits(resolved))
        text = dump_lock(fresh)
    except LockError as exc:
        _fail(f"cannot write the lock of recipe {recipe.name!r}: {exc}")
    path = recipe_dir / lock_file_name(recipe.name)
    for ref in sorted(resolved):
        click.echo(f"{ref} {resolved[ref]['version']}")
    if check:
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            click.echo(f"{path.name} is up to date")
            return
        click.echo(f"{path.name} would change", err=True)
        sys.exit(1)
    path.write_text(text, encoding="utf-8")
    click.echo(f"wrote {path}")
