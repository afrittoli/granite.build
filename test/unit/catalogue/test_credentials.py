#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Per-catalogue credentials and the store scope they imply.

A public catalogue is fetched with the service token for its host, else
anonymously: never with a space secret.  A private catalogue names a
``credential`` secret; only that token is tried, and its trees are stored
under the fetching space's own scope, read by no other space.

Nothing here touches the network: every ``https://`` fetch is rewritten to the
local bare repo the release helper made, with the credentials stripped, while
the env it *would* have received is recorded.
"""

import base64
import shutil
from pathlib import Path
from typing import List

import pytest
from libgbtest.catalogue import release_catalogue
from pydantic import ValidationError

import gbserver.catalogue.store as store_module
from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
    CatalogueStore,
    parse_catalogue_entries,
)
from gbserver.catalogue.store import SHARED_SCOPE, space_scope, uri_digest
from gbserver.types.deployment import (
    CatalogueSignerConfig,
    GBServerDeploymentSettings,
)

#: The https stand-in host of the catalogue uri in these tests.
HOST = "example.com"
#: The env var holding the service token for it.
SERVICE_ENV = "GBSERVER_GIT_TOKEN_EXAMPLE_COM"


def _settings(tmp_path: Path, released, uri: str, **overrides):
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=[HOST, "localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(
                name="acme-ci", public_key_file=str(released.public_key)
            )
        ],
        catalogue_record_sources=[
            {
                "uri": uri,
                "sources": [{"kind": "git", "uri": released.records_uri}],
            }
        ],
    )
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _entry(released, uri: str, **overrides) -> CatalogueEntry:
    return CatalogueEntry(**{**released.entry("acme"), "uri": uri, **overrides})


def _https_entry(released, **overrides) -> CatalogueEntry:
    return _entry(released, f"git+https://{HOST}/acme/eval-steps", **overrides)


def _serve_locally(bare: Path, calls: List, monkeypatch) -> None:
    """Record every git call; serve ``https://`` fetches from the bare repo.

    The recorded env is what git would have received, credentials included;
    the rewritten fetch itself runs without them, so a token is never sent
    anywhere (there is no network to send it to).
    """
    real = store_module._run_git

    def fake(args, cwd, env):
        calls.append((list(args), dict(env)))
        urls = [i for i, a in enumerate(args) if str(a).startswith("https://")]
        if args and args[0] == "fetch" and urls:
            rewritten = list(args)
            rewritten[urls[0]] = f"file://{bare}"
            return real(rewritten, cwd, {})
        return real(args, cwd, env)

    monkeypatch.setattr(store_module, "_run_git", fake)


def _https_fetches(calls: List) -> List:
    """The recorded ``(args, env)`` of the catalogue fetches over https."""
    return [
        (a, e)
        for a, e in calls
        if a and a[0] == "fetch" and any(str(x).startswith("https://") for x in a)
    ]


def _tokens(env: dict) -> List[str]:
    """The tokens a fetch env carries, decoded from the Basic auth header."""
    tokens = []
    for key, value in env.items():
        if key.startswith("GIT_CONFIG_VALUE_") and "Basic " in value:
            tokens.append(base64.b64decode(value.split("Basic ", 1)[1]).decode("utf-8"))
    return tokens


def _no_token_anywhere(calls: List, token: str) -> None:
    """The token (raw or encoded) never reaches a git invocation."""
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    for _, env in calls:
        assert token not in env.values()
        assert encoded not in env.values()


# -- public catalogues -------------------------------------------------------


def test_public_catalogue_uses_the_service_token_not_space_secrets(
    tmp_path, monkeypatch
):
    released = release_catalogue(tmp_path)
    monkeypatch.setenv(SERVICE_ENV, "svc-token")
    calls: List = []
    _serve_locally(released.bare, calls, monkeypatch)
    entry = _https_entry(released)
    resolver = CatalogueResolver(
        _settings(tmp_path, released, entry.uri),
        secrets={"GIT_TOKEN_EXAMPLE_COM": "space-token"},
        space_name="alpha",
    )
    opened = resolver.open(entry)
    assert opened.signer == "acme-ci" and not opened.errors
    fetches = _https_fetches(calls)
    # The service token worked on the first try: one fetch, no more attempts.
    assert len(fetches) == 1
    assert _tokens(fetches[0][1]) == ["x-access-token:svc-token"]
    _no_token_anywhere(calls, "space-token")


def test_public_catalogue_is_fetched_anonymously_without_a_service_token(
    tmp_path, monkeypatch
):
    released = release_catalogue(tmp_path)
    monkeypatch.delenv(SERVICE_ENV, raising=False)
    calls: List = []
    _serve_locally(released.bare, calls, monkeypatch)
    entry = _https_entry(released)
    resolver = CatalogueResolver(
        _settings(tmp_path, released, entry.uri),
        secrets={"GIT_TOKEN_EXAMPLE_COM": "space-token"},
        space_name="alpha",
    )
    opened = resolver.open(entry)
    assert opened.signer == "acme-ci"
    fetches = _https_fetches(calls)
    assert len(fetches) == 1  # anonymous, no fallback needed
    assert _tokens(fetches[0][1]) == []  # no credential at all
    _no_token_anywhere(calls, "space-token")


def test_public_catalogue_fetched_once_is_shared_by_two_spaces(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    monkeypatch.delenv(SERVICE_ENV, raising=False)
    calls: List = []
    _serve_locally(released.bare, calls, monkeypatch)
    entry = _https_entry(released)
    settings = _settings(tmp_path, released, entry.uri)
    alpha = CatalogueResolver(
        settings, secrets={"GIT_TOKEN_EXAMPLE_COM": "alpha-token"}, space_name="alpha"
    )
    beta = CatalogueResolver(settings, secrets={}, space_name="beta")
    opened_a = alpha.open(entry)
    opened_b = beta.open(entry)
    # One fetch, one tree, both spaces: the shared scope.
    assert len(_https_fetches(calls)) == 1
    assert opened_a.root == opened_b.root
    assert opened_b.root == (
        tmp_path / "store" / SHARED_SCOPE / uri_digest(entry.uri) / released.commit
    )


# -- private catalogues ------------------------------------------------------


def test_private_catalogue_uses_only_the_named_secret(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    monkeypatch.setenv(SERVICE_ENV, "svc-token")
    calls: List = []
    _serve_locally(released.bare, calls, monkeypatch)
    entry = _https_entry(released, credential="ACME_TOKEN")
    resolver = CatalogueResolver(
        _settings(tmp_path, released, entry.uri),
        secrets={"ACME_TOKEN": "priv-token", "GIT_TOKEN_EXAMPLE_COM": "space-token"},
        space_name="alpha",
    )
    opened = resolver.open(entry)
    assert opened.signer == "acme-ci" and not opened.errors
    fetches = _https_fetches(calls)
    # Only the credential's token is tried: one attempt, no service token,
    # no host-wide space secret, no anonymous fallback.
    assert len(fetches) == 1
    assert _tokens(fetches[0][1]) == ["x-access-token:priv-token"]
    _no_token_anywhere(calls, "svc-token")
    _no_token_anywhere(calls, "space-token")


def test_private_catalogue_with_a_missing_secret_fails(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    calls: List = []
    _serve_locally(released.bare, calls, monkeypatch)
    entry = _https_entry(released, credential="ACME_TOKEN")
    resolver = CatalogueResolver(
        _settings(tmp_path, released, entry.uri),
        secrets={"ANOTHER_SECRET": "x"},
        space_name="alpha",
    )
    with pytest.raises(CatalogueError) as err:
        resolver.open(entry)
    # The error names the catalogue and the secret's name, never its value.
    assert "'acme'" in str(err.value)
    assert "ACME_TOKEN" in str(err.value)
    assert "ANOTHER_SECRET" not in str(err.value)
    # Refused before any git ran: nothing was fetched, no tree was read.
    assert not [a for a, _ in calls if a and a[0] == "fetch"]
    assert not (tmp_path / "store").exists()


def test_a_space_without_the_secret_never_reads_another_spaces_tree(
    tmp_path, monkeypatch
):
    released = release_catalogue(tmp_path)
    calls: List = []
    _serve_locally(released.bare, calls, monkeypatch)
    entry = _https_entry(released, credential="ACME_TOKEN")
    settings = _settings(tmp_path, released, entry.uri)
    alpha = CatalogueResolver(
        settings, secrets={"ACME_TOKEN": "a-token"}, space_name="alpha"
    )
    tree_a = alpha.open(entry).root
    assert tree_a == (
        tmp_path
        / "store"
        / space_scope("alpha")
        / uri_digest(entry.uri)
        / released.commit
    )
    assert tree_a.is_dir()

    beta = CatalogueResolver(settings, secrets={}, space_name="beta")
    fetches_before = len(_https_fetches(calls))
    with pytest.raises(CatalogueError, match="ACME_TOKEN"):
        beta.open(entry)
    # No new fetch, and nothing landed in beta's scope.
    assert len(_https_fetches(calls)) == fetches_before
    assert not (tmp_path / "store" / space_scope("beta")).exists()
    assert tree_a.is_dir()  # alpha's copy is untouched


def test_a_space_with_its_own_credential_fetches_its_own_copy(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    calls: List = []
    _serve_locally(released.bare, calls, monkeypatch)
    entry = _https_entry(released, credential="ACME_TOKEN")
    settings = _settings(tmp_path, released, entry.uri)
    alpha = CatalogueResolver(
        settings, secrets={"ACME_TOKEN": "a-token"}, space_name="alpha"
    )
    beta = CatalogueResolver(
        settings, secrets={"ACME_TOKEN": "b-token"}, space_name="beta"
    )
    tree_a = alpha.open(entry).root
    tree_b = beta.open(entry).root
    # Separate scopes, separate trees: each space fetched its own copy.
    assert tree_a != tree_b
    assert tree_a.parent == (
        tmp_path / "store" / space_scope("alpha") / uri_digest(entry.uri)
    )
    assert tree_b.parent == (
        tmp_path / "store" / space_scope("beta") / uri_digest(entry.uri)
    )
    fetches = _https_fetches(calls)
    assert len(fetches) == 2
    assert _tokens(fetches[0][1]) == ["x-access-token:a-token"]
    assert _tokens(fetches[1][1]) == ["x-access-token:b-token"]


def test_verification_results_are_cached_per_scope(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    calls: List = []
    _serve_locally(released.bare, calls, monkeypatch)
    entry = _https_entry(released, credential="ACME_TOKEN")
    settings = _settings(tmp_path, released, entry.uri)
    verify = []
    monkeypatch.setattr(
        "gbserver.catalogue.resolver.verify_release",
        lambda *a, **k: verify.append(1) or "acme-ci",
    )
    alpha = CatalogueResolver(
        settings, secrets={"ACME_TOKEN": "a-token"}, space_name="alpha"
    )
    beta = CatalogueResolver(
        settings, secrets={"ACME_TOKEN": "b-token"}, space_name="beta"
    )
    assert alpha.open(entry).signer == "acme-ci"
    assert beta.open(entry).signer == "acme-ci"
    assert len(verify) == 2  # no scope could read the other's result
    assert alpha.open(entry).signer == "acme-ci"
    assert len(verify) == 2  # within a scope, the result is reused


# -- lineage -----------------------------------------------------------------


def test_lineage_records_public_access(tmp_path):
    released = release_catalogue(tmp_path)
    entry = _entry(released, released.uri)
    hit = CataloguePool(
        [entry], CatalogueResolver(_settings(tmp_path, released, entry.uri))
    ).lookup("eval/toy-accuracy")
    assert hit is not None and hit.lineage()["access"] == "public"


def test_lineage_records_private_access(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    calls: List = []
    _serve_locally(released.bare, calls, monkeypatch)
    entry = _https_entry(released, credential="ACME_TOKEN")
    hit = CataloguePool(
        [entry],
        CatalogueResolver(
            _settings(tmp_path, released, entry.uri),
            secrets={"ACME_TOKEN": "priv-token"},
            space_name="alpha",
        ),
    ).lookup("eval/toy-accuracy")
    assert hit is not None and hit.lineage()["access"] == "private"


# -- the credential field ----------------------------------------------------


@pytest.mark.parametrize("credential", ["ACME_TOKEN", "A", "TOKEN_1"])
def test_credential_accepts_env_var_like_names(credential):
    entry = CatalogueEntry(
        name="x",
        uri="git+https://example.com/r",
        version="1.0.0",
        commit="a" * 40,
        credential=credential,
    )
    assert entry.credential == credential and entry.is_private


@pytest.mark.parametrize(
    "credential", ["bad-name", "lower", "1STARTS_WITH_DIGIT", "HAS SPACE", "ÜNI"]
)
def test_credential_rejects_other_names(credential):
    with pytest.raises(ValidationError, match="credential"):
        CatalogueEntry(
            name="x",
            uri="git+https://example.com/r",
            version="1.0.0",
            commit="a" * 40,
            credential=credential,
        )


def test_parse_catalogue_entries_rejects_a_bad_credential():
    with pytest.raises(CatalogueError, match="credential"):
        parse_catalogue_entries(
            [
                {
                    "name": "x",
                    "uri": "git+https://example.com/r",
                    "version": "1.0.0",
                    "commit": "a" * 40,
                    "credential": "nope",
                }
            ]
        )


def test_credential_is_ignored_for_file_catalogues(tmp_path):
    released = release_catalogue(tmp_path)
    root = tmp_path / "cat"
    from libgbtest.catalogue import DEMO_REPOS

    shutil.copytree(DEMO_REPOS / "acme-eval-steps", root)
    # A file:// catalogue is live and public: the credential is ignored, and
    # no secret named by it is required.
    entry = CatalogueEntry(
        name="dev", uri=f"file://{root}", credential="NO_SUCH_SECRET"
    )
    opened = CatalogueResolver(
        _settings(tmp_path, released, entry.uri, development_server=True)
    ).open(entry)
    assert opened.unreleased and not opened.entry.is_private


# -- store layout ------------------------------------------------------------


def test_trees_under_the_old_layout_are_fetched_again(tmp_path):
    released = release_catalogue(tmp_path)
    entry = _entry(released, released.uri)
    old = tmp_path / "store" / uri_digest(released.uri) / released.commit
    old.mkdir(parents=True)
    (old / "sentinel").write_text("stale")
    opened = CatalogueResolver(_settings(tmp_path, released, entry.uri)).open(entry)
    assert opened.root == (
        tmp_path / "store" / SHARED_SCOPE / uri_digest(released.uri) / released.commit
    )
    assert not (opened.root / "sentinel").exists()  # fetched again, not reused


def test_space_scope_hashes_the_space_name():
    assert space_scope("alpha") != space_scope("beta")
    assert space_scope("alpha").startswith("space-")
    assert len(space_scope("alpha")) == len("space-") + 16
    assert space_scope("") != SHARED_SCOPE


def test_private_catalogue_without_a_space_name_is_refused(tmp_path, monkeypatch):
    from gbserver.catalogue.config import CatalogueEntry
    from gbserver.catalogue.errors import CatalogueError
    from gbserver.catalogue.resolver import CatalogueResolver

    resolver = CatalogueResolver(secrets={"TOK": "x"}, space_name="")
    entry = CatalogueEntry(
        name="acme",
        uri="git+https://example.com/a.git",
        version="1.0.0",
        commit="0" * 40,
        credential="TOK",
    )
    with pytest.raises(CatalogueError, match="space's name"):
        resolver._scope(entry)
