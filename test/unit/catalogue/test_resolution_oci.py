#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Catalogues pinned as ``oci://`` artifacts by digest, from a fake registry.

The registry is :class:`libgbtest.oci.FakeRegistry` routed in place of
``requests.Session``: nothing opens a socket.
"""

import shutil

import pytest
from libgbtest.catalogue import (
    approve_release,
    git_approval_source,
    new_keypair,
    oci_entry,
    publish_release_oci,
    push_approval_referrer,
    release_catalogue,
)
from libgbtest.oci import FakeRegistry, serve

from gbcommon.catalogue.distribution import (
    RECORD_MEDIA_TYPE,
    HttpAccess,
    push_referrer,
)
from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
)
from gbserver.catalogue import store as store_module
from gbserver.types.deployment import CatalogueSignerConfig, GBServerDeploymentSettings

REGISTRY = "https://registry.example"
REPOSITORY = "acme/eval-steps"
PUSH = HttpAccess(username="ci", password="s3cret")


@pytest.fixture(name="released")
def _released(tmp_path):
    return release_catalogue(tmp_path, key_stem="acme-ci")


@pytest.fixture(name="registry")
def _registry(monkeypatch):
    registry = FakeRegistry(REGISTRY)
    serve(monkeypatch, registry)
    return registry


def _settings(tmp_path, released, **overrides):
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["registry.example", "auth.example", "localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(
                name="acme-ci", public_key_file=str(released.public_key)
            )
        ],
    )
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _entry(released, manifest, **extra) -> CatalogueEntry:
    return CatalogueEntry(
        **oci_entry(released, "acme", REGISTRY, REPOSITORY, manifest), **extra
    )


def _open(tmp_path, released, manifest, **overrides):
    return CatalogueResolver(_settings(tmp_path, released, **overrides)).open(
        _entry(released, manifest)
    )


def _lineage(opened):
    pool = CataloguePool([opened.entry], CatalogueResolver())
    pool._opened[opened.entry.name] = opened
    hit = pool.lookup("eval/toy-accuracy")
    assert hit is not None
    return hit.lineage()


def _tampered(tmp_path, released):
    tampered = tmp_path / "tampered"
    shutil.copytree(released.pristine, tampered)
    step_file = next(p for p in sorted(tampered.rglob("*.sh")))
    step_file.write_text(step_file.read_text() + "\necho tampered\n")
    return tampered


def test_artifact_pin_verifies_and_is_served(tmp_path, released, registry):
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    opened = _open(tmp_path, released, digest)
    assert opened.signer == "acme-ci" and opened.verification == "verified"
    entry = opened.entry
    assert opened.record_source == f"artifact {entry.uri}"
    assert opened.root.name == digest.replace(":", "-")
    assert (opened.root / "catalogue.yaml").is_file()
    lineage = _lineage(opened)
    assert lineage["channel"] == "oci" and lineage["digest"] == digest


def test_second_resolution_makes_no_http_request(tmp_path, released, registry):
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    _open(tmp_path, released, digest)
    seen = len(registry.log)
    assert _open(tmp_path, released, digest).signer == "acme-ci"
    assert len(registry.log) == seen


def test_tree_only_artifact_uses_its_release_referrer(tmp_path, released, registry):
    digest = publish_release_oci(
        released, REGISTRY, REPOSITORY, tmp_path, tree_only=True
    )
    opened = _open(tmp_path, released, digest)
    assert opened.signer == "acme-ci"
    assert opened.record_source.startswith("referrer sha256:")
    assert opened.record_source.endswith(f" of {opened.entry.uri}")


def test_tree_only_without_record_fails(tmp_path, released, registry):
    digest = publish_release_oci(
        released,
        REGISTRY,
        REPOSITORY,
        tmp_path,
        tree_only=True,
        release_referrer=False,
    )
    with pytest.raises(CatalogueError) as err:
        _open(tmp_path, released, digest)
    assert err.value.reason.startswith("no release record: ")


def test_candidate_order_bundle_then_referrers_then_sources(
    tmp_path, released, registry
):
    # The artifact carries a record signed by mallory; its referrer and a
    # git record source hold the trusted one.  The referrer comes first.
    mallory = new_keypair(tmp_path, "mallory")
    from gbcommon.catalogue.signing import sign_blob

    bad = sign_blob(released.record_json, mallory[0].read_bytes())
    digest = publish_release_oci(
        released, REGISTRY, REPOSITORY, tmp_path, signature=bad
    )
    push_referrer(
        REGISTRY,
        REPOSITORY,
        digest,
        RECORD_MEDIA_TYPE,
        released.record_json,
        RECORD_MEDIA_TYPE,
        released.signature,
    )
    sources = released.record_sources()
    sources["uri"] = _entry(released, digest).identity_uri
    opened = _open(tmp_path, released, digest, catalogue_record_sources=[sources])
    assert opened.record_source.startswith("referrer sha256:")


def test_record_source_used_when_bundle_and_referrers_fail(
    tmp_path, released, registry
):
    digest = publish_release_oci(
        released,
        REGISTRY,
        REPOSITORY,
        tmp_path,
        tree_only=True,
        release_referrer=False,
    )
    sources = released.record_sources()
    sources["uri"] = _entry(released, digest).identity_uri
    opened = _open(tmp_path, released, digest, catalogue_record_sources=[sources])
    assert opened.record_source == f"git {released.records_uri}"


def test_tampered_tree_is_refused(tmp_path, released, registry):
    digest = publish_release_oci(
        released, REGISTRY, REPOSITORY, tmp_path, tree=_tampered(tmp_path, released)
    )
    with pytest.raises(CatalogueError, match="hash"):
        _open(tmp_path, released, digest)
    # NS-2: the record passed, so the bundle is installed; only verify_tree
    # fails, and that result is not cached (no tree.json).  The old
    # expectation of an empty store belonged to the monolithic open().
    store = tmp_path / "store"
    assert list(store.glob("shared/*/sha256-*/catalogue.yaml"))
    assert not list(store.glob("shared/*/sha256-*.meta/*.tree.json"))
    with pytest.raises(CatalogueError, match="hash"):
        _open(tmp_path, released, digest, catalogue_policy="off")


def test_commit_mismatch_is_refused(tmp_path, released, registry):
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    values = oci_entry(released, "acme", REGISTRY, REPOSITORY, digest)
    values["commit"] = "e" * 40
    with pytest.raises(CatalogueError, match=f"not {'e' * 40}"):
        CatalogueResolver(_settings(tmp_path, released)).open(CatalogueEntry(**values))


def test_unknown_digest_fails_to_fetch(tmp_path, released, registry):
    publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    with pytest.raises(CatalogueError) as err:
        _open(tmp_path, released, "sha256:" + "1" * 64)
    assert err.value.reason.startswith("cannot fetch: ")


def test_entry_digest_must_match_the_uri(tmp_path, released, registry):
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    registry.log.clear()
    entry = _entry(released, digest, digest="sha256:" + "2" * 64)
    with pytest.raises(CatalogueError, match="differs from the uri's digest"):
        CatalogueResolver(_settings(tmp_path, released)).open(entry)
    assert registry.log == []


def test_tag_pin_is_refused(tmp_path, released, registry):
    entry = CatalogueEntry(
        name="acme",
        uri=f"oci://registry.example/{REPOSITORY}:1.0.0",
        version=released.version,
        commit=released.commit,
    )
    with pytest.raises(CatalogueError) as err:
        CatalogueResolver(_settings(tmp_path, released)).open(entry)
    assert err.value.reason == "an oci catalogue must be pinned by digest"
    assert registry.log == []


def test_disallowed_registry_host_is_refused_without_http(tmp_path, released, registry):
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    registry.log.clear()
    with pytest.raises(CatalogueError) as err:
        _open(tmp_path, released, digest, catalogue_allowed_hosts=["auth.example"])
    assert err.value.reason == (
        "host 'registry.example' is not in catalogue_allowed_hosts"
    )
    assert registry.log == []


def test_disallowed_record_source_host_is_refused_without_http(
    tmp_path, released, registry, monkeypatch
):
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    registry.log.clear()
    monkeypatch.setattr(
        store_module, "_run_git", lambda *a, **k: pytest.fail("git must not run")
    )
    sources = {
        "uri": _entry(released, digest).identity_uri,
        "sources": [{"kind": "git", "uri": "git+https://records.example.com/r"}],
    }
    with pytest.raises(
        CatalogueError, match="record source host 'records.example.com'"
    ):
        _open(tmp_path, released, digest, catalogue_record_sources=[sources])
    assert registry.log == []


def _bearer_registry(monkeypatch, **kwargs):
    registry = FakeRegistry(
        REGISTRY, auth="bearer", username="ci", password="s3cret", **kwargs
    )
    serve(monkeypatch, registry)
    return registry


def test_bearer_registry_with_the_server_credential(tmp_path, released, monkeypatch):
    registry = _bearer_registry(monkeypatch)
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path, access=PUSH)
    with pytest.raises(CatalogueError, match="401"):
        _open(tmp_path, released, digest)
    monkeypatch.setenv("GBSERVER_CATALOGUE_CREDENTIAL_REGISTRY_EXAMPLE", "ci:s3cret")
    assert _open(tmp_path, released, digest).signer == "acme-ci"
    # The credential went to the realm only as basic auth, never in a URL.
    assert all("s3cret" not in url for _method, url, _headers in registry.log)


def test_bearer_registry_anonymous_pull(tmp_path, released, monkeypatch):
    _bearer_registry(monkeypatch, anonymous_pull=True)
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path, access=PUSH)
    assert _open(tmp_path, released, digest).signer == "acme-ci"


def test_disallowed_realm_host_is_refused(tmp_path, released, monkeypatch):
    registry = _bearer_registry(monkeypatch, anonymous_pull=True)
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path, access=PUSH)
    registry.log.clear()
    with pytest.raises(CatalogueError, match="auth.example is not allowed"):
        _open(tmp_path, released, digest, catalogue_allowed_hosts=["registry.example"])
    assert not registry.requests_to("https://auth.example")


def test_private_pin_uses_only_its_secret(tmp_path, released, monkeypatch):
    registry = FakeRegistry(REGISTRY, auth="basic", username="ci", password="s3cret")
    serve(monkeypatch, registry)
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path, access=PUSH)
    registry.log.clear()
    monkeypatch.setenv("GBSERVER_CATALOGUE_CREDENTIAL_REGISTRY_EXAMPLE", "ci:s3cret")
    entry = _entry(released, digest, credential="ACME_OCI")
    settings = _settings(tmp_path, released)
    with pytest.raises(CatalogueError, match="no secret 'ACME_OCI'"):
        CatalogueResolver(settings, secrets={}, space_name="team").open(entry)
    assert registry.log == []
    opened = CatalogueResolver(
        settings, secrets={"ACME_OCI": "ci:s3cret"}, space_name="team"
    ).open(entry)
    assert opened.signer == "acme-ci"
    assert _lineage(opened)["access"] == "private"


def _approval_settings(security, **extra):
    return dict(
        catalogue_require_approval=True,
        catalogue_approvers=[
            CatalogueSignerConfig(name="org-security", public_key_file=str(security[1]))
        ],
        **extra,
    )


def test_approval_referrer_of_the_digest(tmp_path, released, registry):
    security = new_keypair(tmp_path, "security")
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    with pytest.raises(CatalogueError) as err:
        _open(tmp_path, released, digest, **_approval_settings(security))
    assert f"referrers of {_entry(released, digest).uri}: no approval referrer" in (
        err.value.reason
    )
    push_approval_referrer(released, security, REGISTRY, REPOSITORY, digest)
    opened = _open(tmp_path, released, digest, **_approval_settings(security))
    assert opened.approval == "approved" and opened.approver == "org-security"
    assert opened.approval_source == f"referrers of {opened.entry.uri}"


def test_approval_referrer_by_mallory_then_git_source(tmp_path, released, registry):
    security = new_keypair(tmp_path, "security")
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    push_approval_referrer(
        released, new_keypair(tmp_path, "mallory"), REGISTRY, REPOSITORY, digest
    )
    approvals = tmp_path / "approvals.git"
    approve_release(released, security, approvals)
    sources = git_approval_source(released, approvals)
    sources["uri"] = _entry(released, digest).identity_uri
    sources["sources"] = []
    opened = _open(
        tmp_path,
        released,
        digest,
        **_approval_settings(security, catalogue_record_sources=[sources]),
    )
    assert opened.approval_source == f"git git+file://{approvals}"


def test_oci_approval_source_reads_referrers_of_the_version_tag(
    tmp_path, released, registry
):
    security = new_keypair(tmp_path, "security")
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    approvals_repo = "security/approvals"
    # The approvals repository holds the release tagged with its version.
    approval_subject = publish_release_oci(released, REGISTRY, approvals_repo, tmp_path)
    push_approval_referrer(
        released, security, REGISTRY, approvals_repo, approval_subject
    )
    sources = {
        "uri": _entry(released, digest).identity_uri,
        "approval_sources": [
            {"kind": "oci", "registry": REGISTRY, "repository": approvals_repo}
        ],
    }
    opened = _open(
        tmp_path,
        released,
        digest,
        **_approval_settings(security, catalogue_record_sources=[sources]),
    )
    assert opened.approval == "approved"
    assert opened.approval_source == f"oci {REGISTRY}/{approvals_repo}"


def test_git_pin_with_an_oci_approval_source(tmp_path, released, registry):
    security = new_keypair(tmp_path, "security")
    subject = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    push_approval_referrer(released, security, REGISTRY, REPOSITORY, subject)
    sources = released.record_sources()
    sources["approval_sources"] = [
        {"kind": "oci", "registry": REGISTRY, "repository": REPOSITORY}
    ]
    opened = CatalogueResolver(
        _settings(
            tmp_path,
            released,
            **_approval_settings(security, catalogue_record_sources=[sources]),
        )
    ).open(CatalogueEntry(**released.entry("acme")))
    assert opened.approval == "approved"
    assert opened.approval_source == f"oci {REGISTRY}/{REPOSITORY}"


def test_policy_off_serves_without_a_signature_check(tmp_path, released, registry):
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    opened = _open(
        tmp_path, released, digest, catalogue_policy="off", catalogue_trusted_signers=[]
    )
    assert opened.verification == "off" and opened.signer == "unverified"


def test_policy_off_tree_only_builds_the_record(tmp_path, released, registry):
    digest = publish_release_oci(
        released,
        REGISTRY,
        REPOSITORY,
        tmp_path,
        tree_only=True,
        release_referrer=False,
    )
    opened = _open(tmp_path, released, digest, catalogue_policy="off")
    assert opened.record.commit == released.commit
    assert opened.verification == "off"


def test_recipe_pins_another_digest_of_the_space_uri(tmp_path, registry):
    from gbserver.catalogue.recipe import parse_recipe

    first = release_catalogue(tmp_path, key_stem="acme-ci")
    second = release_catalogue(
        tmp_path, version="1.1.0", key=(first.private_key, first.public_key)
    )
    digest1 = publish_release_oci(first, REGISTRY, REPOSITORY, tmp_path)
    digest2 = publish_release_oci(second, REGISTRY, REPOSITORY, tmp_path)
    recipe = parse_recipe(
        {
            "name": "eval-smoke",
            "catalogues": [
                {
                    **oci_entry(first, "acme", REGISTRY, REPOSITORY, digest1),
                    "steps": ["eval/toy-accuracy@1"],
                }
            ],
        }
    )
    pool = CataloguePool(
        [_entry(second, digest2)], CatalogueResolver(_settings(tmp_path, first))
    ).with_recipe(recipe)
    hit = pool.lookup("eval/toy-accuracy")
    assert hit is not None
    lineage = hit.lineage()
    assert lineage["pinned_by"] == "recipe"
    assert lineage["version"] == "1.0.0" and lineage["digest"] == digest1
    assert lineage["space_version"] == "1.1.0"


def test_wrong_commit_is_refused_after_a_cached_pass(tmp_path, released, registry):
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    resolver = CatalogueResolver(_settings(tmp_path, released))
    good = _entry(released, digest)
    assert resolver.open(good).verification == "verified"
    bad = good.model_copy(update={"commit": "f" * 40})
    with pytest.raises(CatalogueError, match=f"not {'f' * 40}"):
        resolver.open(bad)
    # The good pin is still served from its own cached result.
    assert resolver.open(good).verification == "verified"


def test_private_pin_secret_is_not_sent_to_another_realm_host(
    tmp_path, released, monkeypatch
):
    registry = FakeRegistry(REGISTRY, auth="bearer", username="ci", password="s3cret")
    serve(monkeypatch, registry)
    digest = publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path, access=PUSH)
    registry.log.clear()
    entry = _entry(released, digest, credential="ACME_OCI")
    with pytest.raises(CatalogueError, match="token realm host auth.example"):
        CatalogueResolver(
            _settings(tmp_path, released),
            secrets={"ACME_OCI": "ci:s3cret"},
            space_name="team",
        ).open(entry)
    assert not registry.requests_to("https://auth.example")
