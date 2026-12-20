#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Branch pins and ``--with-step`` overrides (development servers only)."""

import base64
import io
import shutil
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml
from click.testing import CliRunner
from fastapi import HTTPException
from libgbtest.catalogue import ReleasedCatalogue, git, release_catalogue

from gbcli.commands.command_catalogue import cli as catalogue_cli
from gbcommon.catalogue.overrides import (
    STEP_OVERRIDES_FILE,
    StepOverride,
    StepOverrideError,
    dump_step_overrides,
    load_step_overrides,
    parse_with_step,
)
from gbcommon.uri.space import SpaceURI
from gbcommon.uri.uri import URI
from gbserver.build.space import Space
from gbserver.catalogue import (
    RESOLVED_COMMITS_FILE,
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
    CatalogueStore,
    archive_step_overrides,
    drop_client_resolved_commits,
    install_recorded_commits,
    install_step_overrides,
    override_catalogue_settings,
    override_entries,
    parse_catalogue_entries,
    write_resolved_commits,
)
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings

pytestmark = pytest.mark.standalone

TOY_ACCURACY = "eval/toy-accuracy"
TOY_LATENCY = "eval/toy-latency"


def _settings(
    tmp_path: Path, released: ReleasedCatalogue = None, **overrides
) -> GBServerDeploymentSettings:
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        development_server=True,
    )
    if released is not None:
        values["catalogue_trusted_signers"] = [
            CatalogueSignerConfig(name="ci", public_key_file=str(released.public_key))
        ]
        values["catalogue_record_sources"] = [released.record_sources()]
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _branch_entry(released: ReleasedCatalogue, **extra) -> CatalogueEntry:
    return CatalogueEntry(name="acme", uri=released.uri, branch="main", **extra)


def _advance(tmp_path: Path, released: ReleasedCatalogue, label: str) -> str:
    """Push one more commit to ``main`` of the released bare repo; return it."""
    work = tmp_path / f"advance-{label}"
    git(tmp_path, "clone", "-q", str(released.bare), str(work))
    score = work / "eval/toy-accuracy/bash/bash_scripts/toy-accuracy/score.py"
    score.write_text(score.read_text() + f"\n# {label}\n")
    git(work, "commit", "-q", "-am", f"change {label}")
    git(work, "push", "-q", "origin", "HEAD:main")
    return git(work, "rev-parse", "HEAD")


def _resolve(uri: str) -> Path:
    with SpaceURI.with_current_env_class_name("Bash"):
        return Path(urlparse(URI.get_uri(uri).uri.geturl()).path)


@pytest.fixture(autouse=True)
def _reset_space_uri():
    yield
    SpaceURI.set_baseuris(["file:"], {})


# -- branch pin parsing -------------------------------------------------------


def test_branch_pin_parses_without_version_and_commit():
    (entry,) = parse_catalogue_entries(
        [{"name": "acme", "uri": "git+https://example.com/acme", "branch": "main"}]
    )
    assert entry.branch == "main" and entry.is_development_pin
    assert not entry.version and not entry.commit


@pytest.mark.parametrize(
    "extra",
    [
        {"version": "1.0.0"},
        {"commit": "a" * 40},
        {"version": "1.0.0", "commit": "a" * 40},
    ],
)
def test_branch_with_version_or_commit_is_an_error(extra):
    raw = {"name": "acme", "uri": "git+https://example.com/acme", "branch": "main"}
    with pytest.raises(CatalogueError, match="either branch, or version and commit"):
        parse_catalogue_entries([{**raw, **extra}])


def test_branch_on_a_file_catalogue_is_an_error():
    with pytest.raises(CatalogueError, match="git catalogues only"):
        parse_catalogue_entries(
            [{"name": "dev", "uri": "file:///tmp/cat", "branch": "main"}]
        )


@pytest.mark.parametrize("branch", ["-upload-pack=x", "a..b", "a b", "a/", "x.lock"])
def test_malformed_branch_name_is_an_error(branch):
    with pytest.raises(CatalogueError, match="invalid branch name"):
        parse_catalogue_entries(
            [{"name": "acme", "uri": "git+https://example.com/a", "branch": branch}]
        )


def test_git_pin_without_version_commit_or_branch_is_an_error():
    with pytest.raises(CatalogueError, match="version and commit, or a branch"):
        parse_catalogue_entries([{"name": "acme", "uri": "git+https://example.com/a"}])


# -- refusal on servers that are not development servers ----------------------


def test_branch_pin_is_refused_by_parse_on_a_production_server():
    raw = [{"name": "acme", "uri": "git+https://example.com/acme", "branch": "main"}]
    with pytest.raises(CatalogueError) as err:
        parse_catalogue_entries(raw, development_server=False)
    assert "'acme'" in str(err.value) and "development server" in str(err.value)
    # the CLI, which knows no server, and a development server accept it
    assert parse_catalogue_entries(raw)
    assert parse_catalogue_entries(raw, development_server=True)


def test_branch_pin_is_refused_at_space_load(tmp_path, monkeypatch):
    monkeypatch.setenv("GB_HOME", str(tmp_path / "gbhome"))
    released = release_catalogue(tmp_path)
    space = tmp_path / "space"
    space.mkdir()
    (space / "space.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "dev-space",
                "secret_manager": {"type": "local", "config": {}},
                "catalogues": [
                    {"name": "acme", "uri": released.uri, "branch": "main"}
                ],
            }
        )
    )
    with override_catalogue_settings(_settings(tmp_path, development_server=False)):
        with pytest.raises(CatalogueError, match="'acme'.*development server"):
            Space(f"file://{space}")
    # NS-2: a development pin's tree is its record, so the record phase is
    # eager: the branch head is resolved and fetched at space load.  Use a
    # real repo; the old dummy git+file:///x.git can no longer "load".
    with override_catalogue_settings(_settings(tmp_path, released)):
        Space(f"file://{space}")  # accepted by a development server
        assert SpaceURI.current_catalogues().entries[0].branch == "main"


def test_resolver_refuses_a_branch_pin_on_a_production_server(tmp_path):
    released = release_catalogue(tmp_path)
    resolver = CatalogueResolver(_settings(tmp_path, development_server=False))
    with pytest.raises(CatalogueError, match="'acme'.*development server"):
        resolver.open(_branch_entry(released))
    assert not (tmp_path / "store").exists()


def test_branch_pin_obeys_the_host_allowlist(tmp_path):
    released = release_catalogue(tmp_path)
    resolver = CatalogueResolver(_settings(tmp_path, catalogue_allowed_hosts=[]))
    with pytest.raises(CatalogueError, match="not in catalogue_allowed_hosts"):
        resolver.open(_branch_entry(released))


def test_branch_pin_needs_its_credential(tmp_path):
    released = release_catalogue(tmp_path)
    resolver = CatalogueResolver(_settings(tmp_path), secrets={}, space_name="s")
    with pytest.raises(CatalogueError, match="no secret 'ACME_TOKEN'"):
        resolver.open(_branch_entry(released, credential="ACME_TOKEN"))


def test_missing_branch_is_an_error_naming_it(tmp_path):
    released = release_catalogue(tmp_path)
    entry = CatalogueEntry(name="acme", uri=released.uri, branch="nope")
    with pytest.raises(CatalogueError, match="branch 'nope'.*no branch"):
        CatalogueResolver(_settings(tmp_path)).open(entry)


# -- branch head resolution and lineage --------------------------------------


def test_branch_head_is_resolved_once_per_build(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    calls = {"resolve": 0, "fetch": 0}
    resolve = CatalogueStore.resolve_branch
    fetch_from = CatalogueStore._fetch_from

    def counting_resolve(self, *args, **kwargs):
        calls["resolve"] += 1
        return resolve(self, *args, **kwargs)

    def counting_fetch(*args, **kwargs):
        calls["fetch"] += 1
        return fetch_from(*args, **kwargs)

    monkeypatch.setattr(CatalogueStore, "resolve_branch", counting_resolve)
    monkeypatch.setattr(CatalogueStore, "_fetch_from", staticmethod(counting_fetch))
    resolver = CatalogueResolver(_settings(tmp_path))
    build = CataloguePool([_branch_entry(released)], resolver)
    first = build.lookup(TOY_ACCURACY)
    newer = _advance(tmp_path, released, "one")
    # Later lookups of the same build see the commit the first one resolved.
    again = build.lookup(TOY_ACCURACY)
    other = build.lookup(TOY_LATENCY)
    assert calls == {"resolve": 1, "fetch": 1}
    assert first.catalogue.commit == released.commit
    assert again.catalogue.commit == other.catalogue.commit == released.commit
    # The next build resolves the branch again and serves the new head.
    next_build = CataloguePool([_branch_entry(released)], resolver)
    assert next_build.lookup(TOY_ACCURACY).catalogue.commit == newer
    assert calls == {"resolve": 2, "fetch": 2}


def test_branch_pin_lineage(tmp_path):
    released = release_catalogue(tmp_path)
    pool = CataloguePool(
        [_branch_entry(released)], CatalogueResolver(_settings(tmp_path, released))
    )
    hit = pool.lookup(TOY_ACCURACY)
    lineage = hit.lineage()
    assert lineage["signer"] == "unreleased"
    assert lineage["version"] == ""
    assert lineage["branch"] == "main"
    assert lineage["commit"] == released.commit
    assert lineage["record_source"] == ""
    assert "verification" not in lineage and "override" not in lineage
    assert hit.catalogue.unreleased
    # fetched into the store at the head commit, like a commit pin
    store = CatalogueStore(tmp_path / "store")
    assert store.has_tree(released.uri, released.commit)
    assert hit.catalogue.root == store.tree_dir(released.uri, released.commit)


def test_release_pin_lineage_is_unchanged(tmp_path):
    released = release_catalogue(tmp_path)
    pool = CataloguePool(
        [CatalogueEntry(**released.entry("acme"))],
        CatalogueResolver(_settings(tmp_path, released)),
    )
    lineage = pool.lookup(TOY_ACCURACY).lineage()
    assert lineage["signer"] == "ci" and lineage["version"] == released.version
    assert lineage["commit"] == released.commit
    assert "branch" not in lineage and "override" not in lineage


# -- --with-step values ------------------------------------------------------


def test_with_step_values_parse():
    o = parse_with_step(f"{TOY_ACCURACY}=git+file:///srv/acme.git@main")
    assert o.split() == ("git+file:///srv/acme.git", "main", "")
    o = parse_with_step(f"{TOY_ACCURACY}=git+ssh://git@host/acme.git@{'c' * 40}")
    assert o.split() == ("git+ssh://git@host/acme.git", "", "c" * 40)
    o = parse_with_step(f"{TOY_ACCURACY}=git+https://h/acme@feature/x")
    assert o.split() == ("git+https://h/acme", "feature/x", "")
    o = parse_with_step(f"{TOY_ACCURACY}=file:///work/acme")
    assert o.split() == ("file:///work/acme", "", "") and o.is_file


@pytest.mark.parametrize(
    "value",
    [
        "eval/toy-accuracy",
        "=file:///x",
        "eval/toy-accuracy@1=file:///x",
        "Eval=file:///x",
        "eval/toy-accuracy=file:relative",
        "eval/toy-accuracy=git+ssh://git@host/acme.git",
        "eval/toy-accuracy=git+https://h/acme",
        "eval/toy-accuracy=https://h/acme@main",
        "eval/toy-accuracy=git+https://h/acme@-x",
    ],
)
def test_malformed_with_step_values(value):
    with pytest.raises(StepOverrideError):
        parse_with_step(value)


def test_overrides_file_round_trips_and_refuses_duplicates():
    overrides = [
        StepOverride(TOY_ACCURACY, "file:///a"),
        StepOverride(TOY_LATENCY, "git+file:///b.git@main"),
    ]
    assert load_step_overrides(dump_step_overrides(overrides)) == overrides
    with pytest.raises(StepOverrideError, match="overridden twice"):
        dump_step_overrides([overrides[0], StepOverride(TOY_ACCURACY, "file:///c")])
    with pytest.raises(StepOverrideError):
        load_step_overrides("other: 1\n")


# -- --with-step resolution --------------------------------------------------


def _release_pool(tmp_path: Path, released: ReleasedCatalogue, **settings):
    return CataloguePool(
        [CatalogueEntry(**released.entry("acme"))],
        CatalogueResolver(_settings(tmp_path, released, **settings)),
    )


def _working_tree(tmp_path: Path, released: ReleasedCatalogue) -> Path:
    tree = tmp_path / "work-tree"
    shutil.copytree(released.pristine, tree)
    score = tree / "eval/toy-accuracy/bash/bash_scripts/toy-accuracy/score.py"
    score.write_text(score.read_text() + "\n# work in progress\n")
    return tree


def test_with_step_only_affects_the_named_step(tmp_path):
    released = release_catalogue(tmp_path)
    tree = _working_tree(tmp_path, released)
    base = _release_pool(tmp_path, released)
    pool = base.with_overrides(
        override_entries([StepOverride(TOY_ACCURACY, f"file://{tree}")])
    )
    accuracy = pool.lookup(TOY_ACCURACY)
    latency = pool.lookup(TOY_LATENCY)
    assert accuracy.override and accuracy.catalogue.root == tree
    assert not latency.override and latency.lineage()["signer"] == "ci"
    assert latency.lineage()["version"] == released.version
    # the space's pool itself is left as it was
    assert base.lookup(TOY_ACCURACY).lineage()["signer"] == "ci"
    assert pool.without_overrides().lookup(TOY_ACCURACY).lineage()["signer"] == "ci"


def test_with_step_file_lineage(tmp_path):
    released = release_catalogue(tmp_path)
    tree = _working_tree(tmp_path, released)
    pool = _release_pool(tmp_path, released).with_overrides(
        override_entries([StepOverride(TOY_ACCURACY, f"file://{tree}")])
    )
    lineage = pool.lookup(TOY_ACCURACY).lineage()
    assert lineage["signer"] == "unreleased" and lineage["override"] is True
    assert lineage["uri"] == f"file://{tree}"
    assert lineage["commit"] == "" and lineage["version"] == ""
    assert lineage["catalogue"] == "override-eval-toy-accuracy"


def test_with_step_git_branch_and_commit_lineage(tmp_path):
    released = release_catalogue(tmp_path)
    newer = _advance(tmp_path, released, "wip")
    for ref, branch, commit in (
        ("main", "main", newer),
        (released.commit, None, released.commit),
    ):
        pool = _release_pool(tmp_path, released).with_overrides(
            override_entries([StepOverride(TOY_ACCURACY, f"{released.uri}@{ref}")])
        )
        lineage = pool.lookup(TOY_ACCURACY).lineage()
        assert lineage["override"] is True and lineage["signer"] == "unreleased"
        assert lineage["uri"] == released.uri
        assert lineage["commit"] == commit and lineage["version"] == ""
        assert lineage.get("branch") == branch
        assert pool.lookup(TOY_LATENCY).lineage()["commit"] == released.commit


def test_with_step_of_a_step_the_override_lacks_is_an_error(tmp_path):
    released = release_catalogue(tmp_path)
    tree = _working_tree(tmp_path, released)
    shutil.rmtree(tree / "eval/toy-latency")
    pool = _release_pool(tmp_path, released).with_overrides(
        override_entries([StepOverride(TOY_LATENCY, f"file://{tree}")])
    )
    with pytest.raises(CatalogueError, match="not in the override catalogue"):
        pool.lookup(TOY_LATENCY)


def test_with_step_git_override_is_refused_on_a_production_server(tmp_path):
    released = release_catalogue(tmp_path)
    pool = _release_pool(tmp_path, released, development_server=False).with_overrides(
        override_entries([StepOverride(TOY_ACCURACY, f"{released.uri}@main")])
    )
    with pytest.raises(CatalogueError, match="development server"):
        pool.lookup(TOY_ACCURACY)


def _build_dir(tmp_path: Path, overrides) -> Path:
    build_dir = tmp_path / "build"
    build_dir.mkdir(exist_ok=True)
    (build_dir / STEP_OVERRIDES_FILE).write_text(dump_step_overrides(overrides))
    return build_dir


def _base_uris(tmp_path: Path) -> Path:
    base = tmp_path / "base"
    for step in ("eval/toy-accuracy", "plain"):
        (base / "steps" / step).mkdir(parents=True)
        (base / "steps" / step / "step.yaml").write_text(
            yaml.safe_dump({"name": step, "environment_configs": {"Bash": {}}})
        )
    return base


def test_installed_overrides_resolve_space_uris(tmp_path):
    released = release_catalogue(tmp_path)
    tree = _working_tree(tmp_path, released)
    base = _base_uris(tmp_path)
    SpaceURI.set_baseuris([f"file://{base}"], {})  # a space without catalogues
    build_dir = _build_dir(tmp_path, [StepOverride(TOY_ACCURACY, f"file://{tree}")])
    with override_catalogue_settings(_settings(tmp_path)):
        install_step_overrides(build_dir)
        assert _resolve(f"space://steps/{TOY_ACCURACY}") == tree / TOY_ACCURACY / "bash"
        assert _resolve("space://steps/plain") == base / "steps" / "plain"
        lineage = SpaceURI.catalogue_lineage(f"space://steps/{TOY_ACCURACY}")
        assert lineage["override"] is True
        # a later build without overrides on the same thread drops them
        install_step_overrides(tmp_path / "no-overrides")
        assert not SpaceURI.current_catalogues().overrides
        assert (
            _resolve(f"space://steps/{TOY_ACCURACY}") == base / "steps" / TOY_ACCURACY
        )


def test_installed_overrides_are_refused_on_a_production_server(tmp_path):
    build_dir = _build_dir(tmp_path, [StepOverride(TOY_ACCURACY, "file:///work")])
    with override_catalogue_settings(_settings(tmp_path, development_server=False)):
        with pytest.raises(CatalogueError) as err:
            install_step_overrides(build_dir)
    message = str(err.value)
    assert "'override-eval-toy-accuracy'" in message
    assert "only by a development server" in message


def _zip(files: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def test_submission_with_overrides_is_refused_on_a_production_server(tmp_path):
    from gbserver.api.builds import _confirm_step_overrides_allowed

    overrides = [StepOverride(TOY_ACCURACY, "file:///work")]
    archive = _zip(
        {"build.yaml": "name: b\n", STEP_OVERRIDES_FILE: dump_step_overrides(overrides)}
    )
    assert archive_step_overrides(archive) == overrides
    encoded = base64.b64encode(archive).decode()
    with override_catalogue_settings(_settings(tmp_path, development_server=False)):
        with pytest.raises(HTTPException) as err:
            _confirm_step_overrides_allowed(encoded)
        assert err.value.status_code == 400
        assert "development server" in err.value.detail
        # a build without overrides is not affected
        _confirm_step_overrides_allowed(
            base64.b64encode(_zip({"build.yaml": "name: b\n"})).decode()
        )
    with override_catalogue_settings(_settings(tmp_path)):
        _confirm_step_overrides_allowed(encoded)


# -- CLI ---------------------------------------------------------------------


def _invoke(args):
    return CliRunner(mix_stderr=False).invoke(catalogue_cli, args)


def test_cli_add_branch_writes_a_branch_pin(tmp_path):
    space = tmp_path / "space.yaml"
    space.write_text("name: test\n# keep me\n")
    result = _invoke(
        ["add", str(space), "acme", "--uri", "git+file:///x.git", "--branch", "dev"]
    )
    assert result.exit_code == 0, result.stderr
    assert "development pin" in result.stdout
    data = yaml.safe_load(space.read_text())
    assert data["catalogues"] == [
        {"name": "acme", "uri": "git+file:///x.git", "branch": "dev"}
    ]
    assert "# keep me" in space.read_text()
    # moving to another branch replaces the pin
    result = _invoke(
        ["add", str(space), "acme", "--uri", "git+file:///x.git", "--branch", "next"]
    )
    assert result.exit_code == 0, result.stderr
    assert yaml.safe_load(space.read_text())["catalogues"][0]["branch"] == "next"


@pytest.mark.parametrize(
    "extra, message",
    [
        (
            ["--branch", "dev", "--records", "git+file:///r.git"],
            "--branch pins no release",
        ),
        (["--branch", "dev", "--version", "1.0.0"], "--branch pins no release"),
        (["--branch", "-x"], "invalid branch name"),
        ([], "--records is required"),
    ],
)
def test_cli_add_branch_errors(tmp_path, extra, message):
    space = tmp_path / "space.yaml"
    space.write_text("name: test\n")
    result = _invoke(["add", str(space), "acme", "--uri", "git+file:///x.git", *extra])
    assert result.exit_code == 1 and message in result.stderr
    assert space.read_text() == "name: test\n"


def test_cli_update_on_a_branch_pin_says_to_use_add_version(tmp_path):
    released = release_catalogue(tmp_path)
    space = tmp_path / "space.yaml"
    space.write_text("name: test\n")
    assert (
        _invoke(
            ["add", str(space), "acme", "--uri", released.uri, "--branch", "main"]
        ).exit_code
        == 0
    )
    before = space.read_text()
    result = _invoke(["update", str(space), "acme", "--records", released.records_uri])
    assert result.exit_code == 1
    assert "pinned to branch 'main'" in result.stderr and "--version" in result.stderr
    assert space.read_text() == before
    # add --version moves the branch pin to a release
    result = _invoke(
        [
            "add",
            str(space),
            "acme",
            "--uri",
            released.uri,
            "--records",
            released.records_uri,
            "--version",
            released.version,
        ]
    )
    assert result.exit_code == 0, result.stderr
    assert yaml.safe_load(space.read_text())["catalogues"] == [
        {**released.entry("acme"), "source": released.source}
    ]


def test_cli_add_refuses_a_name_pinned_to_a_release(tmp_path):
    space = tmp_path / "space.yaml"
    space.write_text(
        yaml.safe_dump(
            {
                "name": "t",
                "catalogues": [
                    {
                        "name": "acme",
                        "uri": "git+file:///x.git",
                        "version": "1.0.0",
                        "commit": "a" * 40,
                    }
                ],
            }
        )
    )
    result = _invoke(
        ["add", str(space), "acme", "--uri", "git+file:///x.git", "--branch", "dev"]
    )
    assert result.exit_code == 1 and "already pinned" in result.stderr


def test_build_start_refuses_a_malformed_with_step_before_contacting_the_server():
    from gbcli.services.service_build import build_start

    events = []
    result = build_start(
        "token",
        True,
        filename="does-not-matter.yaml",
        with_steps=["eval/toy-accuracy"],
        callback=lambda callback_event, callback_args: events.append(
            (callback_event, callback_args)
        ),
    )
    assert result is None
    assert events and events[0][0] == "error"
    assert "--with-step must be" in events[0][1]["reason"]


def test_validation_archive_carries_the_overrides_file(tmp_path):
    from gbcli.services.service_build import create_build_archive

    build = tmp_path / "build.yaml"
    build.write_text("name: b\n")
    overrides = tmp_path / STEP_OVERRIDES_FILE
    overrides.write_text(dump_step_overrides([StepOverride(TOY_ACCURACY, "file:///w")]))
    encoded = create_build_archive(
        build, io.BytesIO(), "build.yaml", extra_files=[overrides]
    )
    assert archive_step_overrides(base64.b64decode(encoded)) == [
        StepOverride(TOY_ACCURACY, "file:///w")
    ]


def test_build_creation_refuses_overrides_on_a_production_server(tmp_path):
    from gbserver.build.build import Build

    build_dir = _build_dir(tmp_path, [StepOverride(TOY_ACCURACY, "file:///work")])
    (build_dir / "build.yaml").write_text("name: b\ntargets: {}\n")
    with override_catalogue_settings(_settings(tmp_path, development_server=False)):
        with pytest.raises(ValueError) as err:
            Build(build_dir=build_dir, workspace_dir=tmp_path / "ws")
    assert isinstance(err.value.__cause__, CatalogueError)
    assert "only by a development server" in str(err.value.__cause__)


def _pinned_space(tmp_path, uri: str, credential: str = "ACME_TOKEN") -> Path:
    space = tmp_path / "space.yaml"
    space.write_text("name: test\n")
    result = _invoke(
        [
            "add",
            str(space),
            "acme",
            "--uri",
            uri,
            "--branch",
            "dev",
            "--credential",
            credential,
        ]
    )
    assert result.exit_code == 0, result.stderr
    assert "credential ACME_TOKEN" in result.stdout
    return space


def test_cli_add_keeps_the_credential_only_for_the_same_uri(tmp_path):
    uri = "git+https://git.example.com/acme"
    space = _pinned_space(tmp_path, uri)
    result = _invoke(["add", str(space), "acme", "--uri", uri, "--branch", "next"])
    assert result.exit_code == 0, result.stderr
    assert "; credential ACME_TOKEN" in result.stdout
    (entry,) = yaml.safe_load(space.read_text())["catalogues"]
    assert entry == {
        "name": "acme",
        "uri": uri,
        "branch": "next",
        "credential": "ACME_TOKEN",
    }


def test_cli_add_drops_the_credential_when_the_uri_changes(tmp_path):
    space = _pinned_space(tmp_path, "git+https://git.example.com/acme")
    other = "git+https://elsewhere.example.org/acme"
    result = _invoke(["add", str(space), "acme", "--uri", other, "--branch", "dev"])
    assert result.exit_code == 0, result.stderr
    assert "credential ACME_TOKEN dropped because the uri changed" in result.stdout
    (entry,) = yaml.safe_load(space.read_text())["catalogues"]
    assert "credential" not in entry and entry["uri"] == other
    # --credential names it again on purpose
    result = _invoke(
        [
            "add",
            str(space),
            "acme",
            "--uri",
            other,
            "--branch",
            "dev",
            "--credential",
            "OTHER_TOKEN",
        ]
    )
    assert result.exit_code == 0, result.stderr
    assert "; credential OTHER_TOKEN" in result.stdout
    assert (
        yaml.safe_load(space.read_text())["catalogues"][0]["credential"]
        == "OTHER_TOKEN"
    )


# -- overrides use no credential ----------------------------------------------


def test_anonymous_fetch_urls_use_no_token(monkeypatch):
    from gbserver.catalogue import store as store_module
    from gbserver.utils.git_auth import GitToken

    monkeypatch.setattr(
        store_module,
        "service_token",
        lambda host: GitToken(label="service", token="s3cr3t"),
    )
    for uri in (
        "git+https://git.example.com/acme",
        "git+ssh://git@git.example.com/acme",
    ):
        public = store_module._fetch_urls(uri)
        assert any(label == "service" for label, _, _ in public)
        (attempt,) = store_module._fetch_urls(uri, anonymous=True)
        label, url, env = attempt
        assert label == "anonymous" and url == "https://git.example.com/acme"
        assert not any(k.startswith("GIT_CONFIG_KEY") for k in env)
        assert "s3cr3t" not in repr(env)
        # No credential env at all; _run_git keeps every git call off the
        # user's and the system's config, so no credential helper applies.
        assert env == {}


def test_git_override_is_fetched_anonymously_into_the_space_scope(
    tmp_path, monkeypatch
):
    from gbserver.catalogue import store as store_module
    from gbserver.catalogue.store import space_scope

    released = release_catalogue(tmp_path)
    calls = []
    real = store_module._fetch_urls

    def spy(uri, credential=None, anonymous=False):
        calls.append((credential, anonymous))
        return real(uri, credential, anonymous)

    monkeypatch.setattr(store_module, "_fetch_urls", spy)
    resolver = CatalogueResolver(
        _settings(tmp_path, released), secrets={"ACME_TOKEN": "t"}, space_name="sp"
    )
    pool = CataloguePool([CatalogueEntry(**released.entry("acme"))], resolver)
    pool = pool.with_overrides(
        override_entries([StepOverride(TOY_ACCURACY, f"{released.uri}@main")])
    )
    hit = pool.lookup(TOY_ACCURACY)
    # both the ls-remote and the fetch: no credential, anonymous
    assert len(calls) == 2 and all(c == (None, True) for c in calls)
    store = CatalogueStore(tmp_path / "store")
    assert hit.catalogue.root == store.tree_dir(
        released.uri, released.commit, space_scope("sp")
    )
    assert not store.has_tree(released.uri, released.commit)  # not shared
    # the space's own release pin still follows the public rule
    calls.clear()
    pool.lookup(TOY_LATENCY)
    assert calls and all(not anonymous for _, anonymous in calls)


# -- a restart serves the commits the first run resolved ----------------------


def test_recorded_commits_pin_a_branch_on_restart(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    resolver = CatalogueResolver(_settings(tmp_path))
    first = CataloguePool([_branch_entry(released)], resolver).with_overrides(
        override_entries([StepOverride(TOY_LATENCY, f"{released.uri}@main")])
    )
    first.lookup(TOY_ACCURACY)
    first.lookup(TOY_LATENCY)
    recorded = first.resolved_commits()
    pin = {"uri": released.uri, "branch": "main", "commit": released.commit}
    assert recorded == {"catalogues": {"acme": pin}, "overrides": {TOY_LATENCY: pin}}
    _advance(tmp_path, released, "after-first-run")
    calls = []
    resolve = CatalogueStore.resolve_branch

    def counting(self, *args, **kwargs):
        calls.append(args)
        return resolve(self, *args, **kwargs)

    monkeypatch.setattr(CatalogueStore, "resolve_branch", counting)
    restart = (
        CataloguePool([_branch_entry(released)], resolver)
        .with_overrides(
            override_entries([StepOverride(TOY_LATENCY, f"{released.uri}@main")])
        )
        .with_recorded_commits(recorded)
    )
    accuracy = restart.lookup(TOY_ACCURACY)
    latency = restart.lookup(TOY_LATENCY)
    assert calls == []  # the branch is not resolved again
    assert accuracy.catalogue.commit == latency.catalogue.commit == released.commit
    assert accuracy.lineage()["branch"] == "main" and latency.lineage()["override"]
    assert accuracy.lineage()["commit"] == released.commit


def test_a_record_for_another_branch_or_uri_is_not_applied(tmp_path):
    released = release_catalogue(tmp_path)
    newer = _advance(tmp_path, released, "newer")
    resolver = CatalogueResolver(_settings(tmp_path))
    for pin in (
        {"uri": released.uri, "branch": "other", "commit": released.commit},
        {
            "uri": "git+file:///elsewhere.git",
            "branch": "main",
            "commit": released.commit,
        },
        {"uri": released.uri, "branch": "main", "commit": "not-a-commit"},
    ):
        pool = CataloguePool([_branch_entry(released)], resolver)
        pool = pool.with_recorded_commits({"catalogues": {"acme": pin}})
        assert pool.lookup(TOY_ACCURACY).catalogue.commit == newer


def _recording_runner(stored):
    """A stand-in runner whose build storage honours should_update."""
    from types import SimpleNamespace

    state = {"row": stored}

    def update_fields(uuid, fields, should_update=None, **kwargs):
        # Like real storage: each update applies to the current row.
        if should_update is not None and not should_update(state["row"]):
            return None
        state["row"] = state["row"].model_copy(update=fields)
        return state["row"]

    return SimpleNamespace(
        stored_build=stored,
        storage=SimpleNamespace(
            build_storage=SimpleNamespace(update_fields=update_fields)
        ),
    )


def test_a_restart_serves_the_commits_the_server_recorded(tmp_path):
    """A restart resolves through the record the runner keeps in
    server-side storage, never through a gb-resolved-commits.yaml the
    client put in the build archive."""
    from gbserver.buildrunner.buildrunner import BuildRunner
    from gbserver.storage.stored_build import StoredBuild
    from gbserver.utils.archive import extract_archive

    released = release_catalogue(tmp_path)
    settings = _settings(tmp_path)
    build_dir = tmp_path / "first-run"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("name: b\n")
    # What a client would plant: the display file names a foreign commit.
    (build_dir / RESOLVED_COMMITS_FILE).write_text(
        yaml.safe_dump(
            {
                "catalogues": {
                    "acme": {"uri": released.uri, "branch": "main", "commit": "f" * 40}
                }
            }
        )
    )
    stored = StoredBuild.create(
        name="b",
        space_name="s",
        source_uri="",
        username="u",
        build_yaml_path=build_dir / "build.yaml",
    )
    runner = _recording_runner(stored)

    def space_pool():
        return CataloguePool([_branch_entry(released)], CatalogueResolver(settings))

    with override_catalogue_settings(settings):
        # first run: a fresh space and pool; a first run serves no record,
        # whatever the archive holds.
        SpaceURI.set_catalogues(space_pool())
        assert install_recorded_commits({}) == {}
        first = _resolve(f"space://steps/acme-eval:{TOY_ACCURACY}")
        BuildRunner._BuildRunner__record_resolved_commits(runner, build_dir)
        # The server-side record, never part of the client archive.
        pin = {"uri": released.uri, "branch": "main", "commit": released.commit}
        assert runner.stored_build.resolved_commits == {"catalogues": {"acme": pin}}
        # The display copy the client planted is replaced by the server's
        # own; nothing reads it back.
        assert yaml.safe_load((build_dir / RESOLVED_COMMITS_FILE).read_text()) == {
            "catalogues": {"acme": pin}
        }
        newer = _advance(tmp_path, released, "between-runs")
        # restart: the build dir comes from the stored archive, whose
        # extraction drops the display copy; the restart serves the
        # server-side record.
        restarted = tmp_path / "restart"
        assert extract_archive(
            runner.stored_build.load_from_build_archive(), restarted
        )
        # As every server extraction site does.
        from gbserver.catalogue import drop_client_resolved_commits

        drop_client_resolved_commits(restarted)
        assert not (restarted / RESOLVED_COMMITS_FILE).exists()
        SpaceURI.set_catalogues(space_pool())
        assert install_recorded_commits(runner.stored_build.resolved_commits)
        again = _resolve(f"space://steps/acme-eval:{TOY_ACCURACY}")
        lineage = SpaceURI.catalogue_lineage(f"space://steps/acme-eval:{TOY_ACCURACY}")
        assert again == first and lineage["commit"] == released.commit != newer
        # the restart does not record again: the first run's record stays.
        BuildRunner._BuildRunner__record_resolved_commits(runner, restarted)
        assert runner.stored_build.resolved_commits == {"catalogues": {"acme": pin}}
        # a new build of the same space follows the branch to its new head
        SpaceURI.set_catalogues(space_pool())
        _resolve(f"space://steps/acme-eval:{TOY_ACCURACY}")
        lineage = SpaceURI.catalogue_lineage(f"space://steps/acme-eval:{TOY_ACCURACY}")
        assert lineage["commit"] == newer


def test_a_build_stored_before_the_record_re_resolves(tmp_path):
    """A build stored before the server-side record existed has an empty
    record: its restart resolves the branch head again, as a first run."""
    released = release_catalogue(tmp_path)
    settings = _settings(tmp_path)
    newer = _advance(tmp_path, released, "between-runs")

    with override_catalogue_settings(settings):
        pool = CataloguePool([_branch_entry(released)], CatalogueResolver(settings))
        SpaceURI.set_catalogues(pool)
        assert install_recorded_commits({}) == {}
        _resolve(f"space://steps/acme-eval:{TOY_ACCURACY}")
        lineage = SpaceURI.catalogue_lineage(f"space://steps/acme-eval:{TOY_ACCURACY}")
        assert lineage["commit"] == newer


def test_drop_client_resolved_commits_removes_the_file(tmp_path):
    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / RESOLVED_COMMITS_FILE).write_text("catalogues: {}\n")
    assert drop_client_resolved_commits(build_dir)
    assert not (build_dir / RESOLVED_COMMITS_FILE).exists()
    assert not drop_client_resolved_commits(build_dir)
    assert not drop_client_resolved_commits(tmp_path / "missing")


def _stored_build_with_client_commits_record(tmp_path):
    """A stored build whose client-supplied archive holds a record."""
    from gbserver.storage.stored_build import StoredBuild

    build_dir = tmp_path / "build"
    build_dir.mkdir()
    (build_dir / "build.yaml").write_text("name: b\n")
    (build_dir / RESOLVED_COMMITS_FILE).write_text(
        yaml.safe_dump({"catalogues": {"acme": {"commit": "f" * 40}}})
    )
    return StoredBuild.create(
        name="b",
        space_name="s",
        source_uri="",
        username="u",
        build_yaml_path=build_dir / "build.yaml",
    )


def test_extracting_a_build_archive_drops_a_client_commits_record(tmp_path):
    """Every extraction drops a client-supplied resolved-commits record:
    only the server's own record, kept in server-side storage, is ever
    served."""
    from types import SimpleNamespace

    from gbserver.buildrunner.buildrunner import BuildRunner

    stored = _stored_build_with_client_commits_record(tmp_path)
    updates = []

    def update_fields(uuid, fields, **kwargs):
        updates.append(fields)
        return stored.model_copy(update=fields)

    runner = SimpleNamespace(
        stored_build=stored,
        storage=SimpleNamespace(
            build_storage=SimpleNamespace(update_fields=update_fields)
        ),
    )

    extracted = tmp_path / "extracted"
    extracted.mkdir()
    assert BuildRunner._BuildRunner__extract_build_archive(runner, stored, extracted)
    assert (extracted / "build.yaml").is_file()
    assert not (extracted / RESOLVED_COMMITS_FILE).exists()
    # The stored archive is not rewritten: the record a restart serves
    # lives in server-side storage, not in the archive.
    assert updates == []


def test_a_build_without_branches_records_nothing(tmp_path):
    released = release_catalogue(tmp_path)
    pool = _release_pool(tmp_path, released)
    pool.lookup(TOY_ACCURACY)
    assert pool.resolved_commits() == {}
    SpaceURI.set_catalogues(pool)
    assert not write_resolved_commits(tmp_path)
