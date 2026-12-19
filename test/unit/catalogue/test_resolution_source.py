#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Signed release sources and source-scoped signers and approvers."""

import pytest
from libgbtest.catalogue import (
    approve_release,
    git_approval_source,
    new_keypair,
    oci_entry,
    publish_release_oci,
    publish_release_pypi,
    pypi_entry,
    release_catalogue,
)
from libgbtest.oci import FakeRegistry, serve
from libgbtest.pypi import PyPIServer

from gbcommon.catalogue.source import canonical_source, same_source
from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
)
from gbserver.types.deployment import (
    CatalogueSignerConfig,
    GBServerDeploymentSettings,
    unscoped_signers,
)

ACME = "https://git.example.com/acme/eval-steps"
COMMUNITY = "https://git.example.com/community/eval-steps"
REGISTRY = "https://registry.example"
REPOSITORY = "acme/eval-steps"


# -- canonical sources ------------------------------------------------------


@pytest.mark.parametrize(
    ("uri", "canonical"),
    [
        (ACME, ACME),
        ("git+https://git.example.com/acme/eval-steps.git", ACME),
        ("git+ssh://git@git.example.com/acme/eval-steps.git@v1.0.0", ACME),
        ("ssh://git@git.example.com:22/acme/eval-steps.git", ACME),
        ("git://git.example.com/acme/eval-steps.git", ACME),
        ("http://git.example.com/acme/eval-steps", ACME),
        ("https://git.example.com:443/acme/eval-steps", ACME),
        ("git@git.example.com:acme/eval-steps.git", ACME),
        # The whole repository path is part of the source, not just owner/repo.
        (
            "https://git.example.com/g/sub/r1",
            "https://git.example.com/g/sub/r1",
        ),
        (
            "https://git.example.com/g/sub/r1.git/",
            "https://git.example.com/g/sub/r1",
        ),
        # A non-default port is part of the source; a default one is not.
        (
            "https://git.example.com:8443/g/sub/r1",
            "https://git.example.com:8443/g/sub/r1",
        ),
        (
            "ssh://git@git.example.com:2222/g/sub/r1.git",
            "https://git.example.com:2222/g/sub/r1",
        ),
        # Host case is folded; owner/repo case is preserved.
        (
            "https://GIT.EXAMPLE.COM/Acme/Eval-Steps",
            "https://git.example.com/Acme/Eval-Steps",
        ),
        ("git+file:///srv/repos/acme-eval.git", "file:///srv/repos/acme-eval"),
        ("file:///srv/repos/acme-eval.git", "file:///srv/repos/acme-eval"),
        ("file:///srv/repos/acme-eval", "file:///srv/repos/acme-eval"),
        ("file:///srv/repos/acme-eval/", "file:///srv/repos/acme-eval"),
        # The demo's http origin keeps its non-default port.
        (
            "http://127.0.0.1:3001/acme/eval-steps",
            "https://127.0.0.1:3001/acme/eval-steps",
        ),
    ],
)
def test_canonical_source(uri, canonical):
    assert canonical_source(uri) == canonical
    assert canonical_source(canonical) == canonical


def test_git_file_is_not_read_as_a_remote_repo():
    """repo_identity alone reads git+file:// as host/owner/repo; the git+
    prefix is stripped first."""
    assert canonical_source("git+file:///srv/a/b.git") == "file:///srv/a/b"
    assert same_source("git+file:///srv/a/b.git", "file:///srv/a/b")
    assert not same_source("git+file:///srv/a/b.git", "https://srv/a/b")


@pytest.mark.parametrize(
    "uri",
    [
        "",
        "  ",
        "https://git.example.com",
        "https://git.example.com/acme",
        "ftp://git.example.com/acme/eval-steps",
        "git+ftp://git.example.com/acme/eval-steps",
        "https://git.example.com/acme/../eval-steps",
        "https://git.example.com/acme/./eval-steps",
        "file:///srv/repos/../acme",
        "file:///srv/repos/./acme",
        "../acme",
    ],
)
def test_canonical_source_refuses_non_repo_uris(uri):
    with pytest.raises(ValueError):
        canonical_source(uri)


def test_same_source():
    assert same_source("git+https://git.example.com/ACME/Eval-Steps.git", ACME)
    assert same_source("http://git.example.com/acme/eval-steps", ACME)
    assert same_source("https://git.example.com:443/acme/eval-steps", ACME)
    assert not same_source(ACME, COMMUNITY)
    assert not same_source("file:///srv/Repo", "file:///srv/repo")
    assert not same_source("", ACME)


def test_same_source_keeps_full_path_and_port():
    assert same_source(
        "https://git.example.com/g/sub/r1",
        "git+https://git.example.com/g/sub/r1.git",
    )
    assert not same_source(
        "https://git.example.com/g/sub/r1",
        "https://git.example.com/g/sub/r2",
    )
    assert same_source(
        "https://git.example.com:8443/o/r",
        "ssh://git@git.example.com:8443/o/r.git",
    )
    assert not same_source(
        "https://git.example.com:8443/o/r",
        "https://git.example.com/o/r",
    )


# -- git pins ---------------------------------------------------------------


def _signer(released, name="acme-ci", sources=(), catalogues=()):
    return CatalogueSignerConfig(
        name=name,
        public_key_file=str(released.public_key),
        sources=list(sources),
        catalogues=list(catalogues),
    )


def _settings(tmp_path, released, signers, **overrides):
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost", "127.0.0.1", "registry.example"],
        catalogue_trusted_signers=signers,
        catalogue_record_sources=[released.record_sources()],
    )
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _open(settings, released):
    return CatalogueResolver(settings).open(CatalogueEntry(**released.entry("acme")))


def test_default_release_source_is_the_bare_repo(tmp_path):
    released = release_catalogue(tmp_path)
    assert released.source == f"file://{released.bare}".removesuffix(".git")
    assert b'"source":"file://' in released.record_json


def test_scoped_signer_accepts_its_source(tmp_path):
    released = release_catalogue(tmp_path, record_source=ACME)
    # Written in another form than the record's canonical one.
    signer = _signer(
        released, sources=["git+ssh://git@git.example.com/acme/eval-steps.git"]
    )
    opened = _open(_settings(tmp_path, released, [signer]), released)
    assert opened.signer == "acme-ci" and opened.verification == "verified"


def test_scoped_signer_matches_the_git_file_pin_uri(tmp_path):
    """A signer scoped to the pin's own git+file uri accepts the default
    release, whose record names the canonical file:// source."""
    released = release_catalogue(tmp_path)
    signer = _signer(released, sources=[released.uri])
    opened = _open(_settings(tmp_path, released, [signer]), released)
    assert opened.signer == "acme-ci"


def test_signer_scoped_to_acme_refuses_source_community(tmp_path):
    released = release_catalogue(tmp_path, record_source=COMMUNITY)
    signer = _signer(released, sources=[ACME])
    with pytest.raises(CatalogueError) as err:
        _open(_settings(tmp_path, released, [signer]), released)
    assert f"no trusted signer for source {COMMUNITY}" in err.value.reason


def test_only_the_signer_of_the_source_may_verify(tmp_path):
    """The acme key signs a community release: the community signer is the
    only one eligible, and its key does not verify."""
    released = release_catalogue(tmp_path, record_source=COMMUNITY)
    _, community_public = new_keypair(tmp_path, "community-ci")
    signers = [
        _signer(released, sources=[ACME]),
        CatalogueSignerConfig(
            name="community-ci",
            public_key_file=str(community_public),
            sources=[COMMUNITY],
        ),
    ]
    with pytest.raises(CatalogueError) as err:
        _open(_settings(tmp_path, released, signers), released)
    assert "tried: community-ci" in err.value.reason
    assert "acme-ci" not in err.value.reason


def test_unscoped_signer_trusts_any_source(tmp_path):
    released = release_catalogue(tmp_path, record_source=COMMUNITY)
    opened = _open(_settings(tmp_path, released, [_signer(released)]), released)
    assert opened.signer == "acme-ci"


def test_sources_and_catalogues_both_apply(tmp_path):
    released = release_catalogue(tmp_path, record_source=ACME)
    signer = _signer(released, sources=[ACME], catalogues=["git+file:///elsewhere.git"])
    with pytest.raises(CatalogueError) as err:
        _open(_settings(tmp_path, released, [signer]), released)
    assert "no trusted signers are configured" in err.value.reason


def test_changing_a_signer_scope_re_verifies(tmp_path):
    released = release_catalogue(tmp_path, record_source=ACME)
    assert _open(
        _settings(tmp_path, released, [_signer(released, sources=[ACME])]), released
    ).signer == ("acme-ci")
    # The cached pass is not reused once the signer no longer covers ACME.
    with pytest.raises(CatalogueError) as err:
        _open(
            _settings(tmp_path, released, [_signer(released, sources=[COMMUNITY])]),
            released,
        )
    assert f"no trusted signer for source {ACME}" in err.value.reason


# -- v1 records (A7) ----------------------------------------------------------


def test_v1_record_is_refused_under_fail(tmp_path):
    released = release_catalogue(tmp_path, record_source="")
    assert b"gb-release-record/v1" in released.record_json
    with pytest.raises(CatalogueError) as err:
        _open(_settings(tmp_path, released, [_signer(released)]), released)
    assert "release record names no source" in err.value.reason
    assert "--source" in err.value.reason


def test_v1_record_is_served_with_a_lineage_error_under_warn(tmp_path):
    released = release_catalogue(tmp_path, record_source="")
    settings = _settings(
        tmp_path, released, [_signer(released)], catalogue_policy="warn"
    )
    opened = _open(settings, released)
    assert opened.verification == "failed" and opened.signer == "unverified"
    assert any("release record names no source" in e for e in opened.errors)
    assert opened.find_step("eval/toy-accuracy", 1) is not None
    pool = CataloguePool([opened.entry], CatalogueResolver(settings))
    pool._opened[opened.entry.name] = opened
    lineage = pool.lookup("eval/toy-accuracy").lineage()
    assert lineage["verification"] == "failed"
    assert any(
        "release record names no source" in e for e in lineage["verification_errors"]
    )


# -- approvers ------------------------------------------------------------------


def _approval_settings(tmp_path, released, approver_sources):
    security = new_keypair(tmp_path, "security")
    approvals = tmp_path / "approvals.git"
    approve_release(released, security, approvals, path="approvals")
    return GBServerDeploymentSettings(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=[_signer(released, sources=[ACME])],
        catalogue_record_sources=[
            git_approval_source(released, approvals, path="approvals")
        ],
        catalogue_require_approval=True,
        catalogue_approvers=[
            CatalogueSignerConfig(
                name="org-security",
                public_key_file=str(security[1]),
                sources=list(approver_sources),
            )
        ],
    )


def test_scoped_approver_approves_its_source(tmp_path):
    released = release_catalogue(tmp_path, record_source=ACME)
    opened = _open(_approval_settings(tmp_path, released, [ACME]), released)
    assert opened.approval == "approved" and opened.approver == "org-security"


def test_approver_scoped_elsewhere_does_not_approve(tmp_path):
    released = release_catalogue(tmp_path, record_source=ACME)
    with pytest.raises(CatalogueError) as err:
        _open(_approval_settings(tmp_path, released, [COMMUNITY]), released)
    assert f"no trusted approver for source {ACME}" in err.value.reason


# -- PyPI and OCI ---------------------------------------------------------------


@pytest.mark.parametrize(("scope", "accepted"), [(ACME, True), (COMMUNITY, False)])
def test_pypi_pin_uses_the_scoped_signer(tmp_path, scope, accepted):
    released = release_catalogue(tmp_path, key_stem="acme-ci", record_source=ACME)
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    _wheel, digest = publish_release_pypi(released, wheels)
    settings = _settings(
        tmp_path,
        released,
        [_signer(released, sources=[scope])],
        catalogue_record_sources=[],
    )
    with PyPIServer(wheels) as index:
        entry = CatalogueEntry(**pypi_entry(released, "acme", index.simple_url, digest))
        if accepted:
            opened = CatalogueResolver(settings).open(entry)
            assert opened.signer == "acme-ci" and opened.verification == "verified"
            return
        with pytest.raises(CatalogueError) as err:
            CatalogueResolver(settings).open(entry)
    assert f"no trusted signer for source {ACME}" in err.value.reason
    # Under fail an unverified bundle is not installed.
    assert not list((tmp_path / "store").glob("shared/*/sha256-*"))


@pytest.mark.parametrize(("scope", "accepted"), [(ACME, True), (COMMUNITY, False)])
def test_oci_pin_uses_the_scoped_signer(tmp_path, monkeypatch, scope, accepted):
    registry = FakeRegistry(REGISTRY)
    serve(monkeypatch, registry)
    released = release_catalogue(tmp_path, key_stem="acme-ci", record_source=ACME)
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    settings = _settings(
        tmp_path,
        released,
        [_signer(released, sources=[scope])],
        catalogue_record_sources=[],
    )
    entry = CatalogueEntry(**oci_entry(released, "acme", REGISTRY, REPOSITORY, digest))
    if accepted:
        opened = CatalogueResolver(settings).open(entry)
        assert opened.signer == "acme-ci" and opened.verification == "verified"
        return
    with pytest.raises(CatalogueError) as err:
        CatalogueResolver(settings).open(entry)
    assert f"no trusted signer for source {ACME}" in err.value.reason


# -- settings -------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        ACME,
        "git+ssh://git@git.example.com/acme/eval-steps.git",
        "https://git.example.com:8443/acme/eval-steps",
        "file:///srv/repos/acme-eval.git",
        "/srv/repos/acme-eval",
    ],
)
def test_signer_sources_accept_absolute_sources(source):
    signer = CatalogueSignerConfig(
        name="ci", public_key_file="ci.pub", sources=[source]
    )
    assert signer.sources == [source]


@pytest.mark.parametrize(
    "source",
    [
        "",
        "  ",
        "relative/path",
        "./relative",
        "../relative",
        "~/repo",
        "file://relative/path",
        "file:relative/path",
    ],
)
def test_signer_sources_refuse_empty_and_relative_local_paths(source):
    with pytest.raises(ValueError):
        CatalogueSignerConfig(
            name="ci", public_key_file="ci.pub", sources=[source]
        )


def test_settings_validate_signer_and_approver_sources():
    with pytest.raises(ValueError):
        GBServerDeploymentSettings(
            catalogue_trusted_signers=[
                {
                    "name": "ci",
                    "public_key_file": "ci.pub",
                    "sources": ["relative/path"],
                }
            ]
        )
    with pytest.raises(ValueError):
        GBServerDeploymentSettings(
            catalogue_approvers=[
                {
                    "name": "security",
                    "public_key_file": "security.pub",
                    "sources": ["relative/path"],
                }
            ]
        )


def test_unscoped_signers_are_listed(tmp_path):
    released = release_catalogue(tmp_path)
    settings = GBServerDeploymentSettings(
        catalogue_trusted_signers=[
            _signer(released, name="any"),
            _signer(released, name="acme", sources=[ACME]),
            _signer(released, name="pinned", catalogues=[released.uri]),
        ],
        catalogue_approvers=[_signer(released, name="sec")],
    )
    assert unscoped_signers(settings) == ["signer any", "approver sec"]
