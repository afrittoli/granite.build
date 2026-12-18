#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Approvals of released catalogues, read from ``git+file`` bare repos."""

import json
import shutil
from pathlib import Path

import pytest
from libgbtest.catalogue import (
    approve_release,
    git_approval_source,
    new_keypair,
    release_catalogue,
)
from pydantic import ValidationError

from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
)
from gbserver.catalogue import store as store_module
from gbserver.types.deployment import (
    CatalogueSignerConfig,
    GBServerDeploymentSettings,
    load_deployment_settings,
)


@pytest.fixture(name="released")
def _released(tmp_path):
    return release_catalogue(tmp_path, key_stem="acme-ci")


@pytest.fixture(name="security")
def _security(tmp_path):
    return new_keypair(tmp_path, "security")


def _catalogue(released) -> str:
    return json.loads(released.record_json)["catalogue"]


def _settings(tmp_path, released, security, *, sources=None, **overrides):
    approvals = tmp_path / "approvals.git"
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost"],
        catalogue_trusted_signers=[
            CatalogueSignerConfig(
                name="acme-ci", public_key_file=str(released.public_key)
            )
        ],
        catalogue_record_sources=[
            (
                sources
                if sources is not None
                else git_approval_source(released, approvals, path="approvals")
            )
        ],
        catalogue_require_approval=True,
        catalogue_approvers=[
            CatalogueSignerConfig(name="org-security", public_key_file=str(security[1]))
        ],
    )
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _entry(released) -> CatalogueEntry:
    return CatalogueEntry(**released.entry("acme"))


def _open(settings, released):
    return CatalogueResolver(settings).open(_entry(released))


def _lineage(opened):
    pool = CataloguePool([opened.entry], CatalogueResolver())
    pool._opened[opened.entry.name] = opened
    hit = pool.lookup("eval/toy-accuracy")
    assert hit is not None
    return hit.lineage()


def test_not_required(tmp_path, released, security):
    settings = _settings(tmp_path, released, security, catalogue_require_approval=False)
    opened = _open(settings, released)
    assert opened.approval == "not-required" and not opened.errors
    lineage = _lineage(opened)
    assert lineage["approval"] == "not-required"
    assert lineage["approver"] == "" and lineage["approval_source"] == ""


def test_approved_release_is_served_and_cached(tmp_path, released, security):
    approvals = tmp_path / "approvals.git"
    approve_release(released, security, approvals, path="approvals")
    opened = _open(_settings(tmp_path, released, security), released)
    assert opened.approval == "approved" and not opened.errors
    assert opened.signer == "acme-ci" and opened.verification == "verified"
    lineage = _lineage(opened)
    assert lineage["approval"] == "approved"
    assert lineage["approver"] == "org-security"
    assert lineage["approval_source"] == f"git git+file://{approvals}/approvals"
    # A verified approval is cached: the approvals repo is not read again.
    shutil.rmtree(approvals)
    assert _open(_settings(tmp_path, released, security), released).approval == (
        "approved"
    )


def test_missing_approval_fails_with_the_exact_message(tmp_path, released, security):
    approvals = tmp_path / "approvals.git"
    other = release_catalogue(tmp_path, version="2.0.0", key_stem="other")
    approve_release(other, security, approvals, path="approvals")  # not ours
    with pytest.raises(CatalogueError) as err:
        _open(_settings(tmp_path, released, security), released)
    catalogue = _catalogue(released)
    assert err.value.reason == (
        f"release {catalogue} {released.version} is not approved: this server "
        "requires an approval signed by one of org-security; "
        f"git git+file://{approvals}/approvals: no approval "
        f"approvals/{catalogue}/{released.version}.json at the tip"
    )


def test_unreachable_approval_source_is_reported(tmp_path, released, security):
    with pytest.raises(CatalogueError) as err:
        _open(_settings(tmp_path, released, security), released)
    assert "is not approved" in err.value.reason
    assert f"git git+file://{tmp_path / 'approvals.git'}/approvals: " in (
        err.value.reason
    )


def test_no_approval_source_configured(tmp_path, released, security):
    settings = _settings(
        tmp_path, released, security, sources=released.record_sources()
    )
    with pytest.raises(CatalogueError) as err:
        _open(settings, released)
    assert err.value.reason == (
        f"release {_catalogue(released)} {released.version} is not approved: "
        "this server requires an approval signed by one of org-security; "
        f"no approval source is configured for {released.uri}"
    )


def test_missing_approval_under_warn_continues(tmp_path, released, security):
    other = release_catalogue(tmp_path, version="2.0.0", key_stem="other")
    approve_release(other, security, tmp_path / "approvals.git", path="approvals")
    settings = _settings(tmp_path, released, security, catalogue_policy="warn")
    opened = _open(settings, released)
    assert opened.approval == "missing"
    assert opened.signer == "acme-ci"
    assert len(opened.errors) == 1
    assert opened.errors[0].startswith(
        f"approval: release {_catalogue(released)} {released.version} is not approved"
    )
    lineage = _lineage(opened)
    assert lineage["approval"] == "missing"
    assert lineage["verification_errors"] == list(opened.errors)


def test_approval_signed_by_mallory_fails(tmp_path, released, security):
    approvals = tmp_path / "approvals.git"
    approve_release(
        released, new_keypair(tmp_path, "mallory"), approvals, path="approvals"
    )
    with pytest.raises(CatalogueError, match="no trusted approver verified"):
        _open(_settings(tmp_path, released, security), released)
    opened = _open(
        _settings(tmp_path, released, security, catalogue_policy="warn"), released
    )
    assert opened.approval == "failed"
    assert "tried: org-security" in opened.errors[0]


def test_approval_signed_with_the_release_key_fails(tmp_path, released, security):
    approvals = tmp_path / "approvals.git"
    approve_release(released, released.private_key, approvals, path="approvals")
    settings = _settings(
        tmp_path,
        released,
        security,
        catalogue_approvers=[
            CatalogueSignerConfig(
                name="acme-ci", public_key_file=str(released.public_key)
            )
        ],
    )
    with pytest.raises(CatalogueError, match="a second key is required"):
        _open(settings, released)


def test_approver_limited_to_another_uri_is_not_used(tmp_path, released, security):
    approvals = tmp_path / "approvals.git"
    approve_release(released, security, approvals, path="approvals")
    settings = _settings(
        tmp_path,
        released,
        security,
        catalogue_approvers=[
            CatalogueSignerConfig(
                name="org-security",
                public_key_file=str(security[1]),
                catalogues=["git+https://example.com/other"],
            )
        ],
    )
    with pytest.raises(CatalogueError) as err:
        _open(settings, released)
    assert "signed by one of (none)" in err.value.reason


def test_approval_added_after_a_failure_passes_next_time(tmp_path, released, security):
    approvals = tmp_path / "approvals.git"
    settings = _settings(tmp_path, released, security)
    with pytest.raises(CatalogueError, match="is not approved"):
        _open(settings, released)
    approve_release(released, security, approvals, path="approvals")
    assert _open(settings, released).approval == "approved"


def test_bad_approval_replaced_by_a_good_one_passes(tmp_path, released, security):
    approvals = tmp_path / "approvals.git"
    approve_release(
        released, new_keypair(tmp_path, "mallory"), approvals, path="approvals"
    )
    settings = _settings(tmp_path, released, security)
    with pytest.raises(CatalogueError, match="no trusted approver"):
        _open(settings, released)
    approve_release(released, security, approvals, path="approvals")
    assert _open(settings, released).approver == "org-security"


def test_disallowed_approval_host_is_refused_without_git(
    tmp_path, released, security, monkeypatch
):
    def no_git(*args, **kwargs):
        raise AssertionError("git must not run")

    monkeypatch.setattr(store_module, "_run_git", no_git)
    sources = released.record_sources()
    sources["approval_sources"] = [
        {"kind": "git", "uri": "git+https://approvals.example.com/sec/approvals"}
    ]
    with pytest.raises(CatalogueError) as err:
        _open(_settings(tmp_path, released, security, sources=sources), released)
    assert err.value.reason == (
        "approval source host 'approvals.example.com' is not in "
        "catalogue_allowed_hosts"
    )


def test_approval_settings_change_reverifies(tmp_path, released, security):
    # Cached without approvals required; requiring them re-verifies.
    settings = _settings(tmp_path, released, security, catalogue_require_approval=False)
    assert _open(settings, released).approval == "not-required"
    with pytest.raises(CatalogueError, match="is not approved"):
        _open(_settings(tmp_path, released, security), released)


def test_file_catalogue_is_refused_when_approval_is_required(
    tmp_path, released, security
):
    settings = _settings(tmp_path, released, security, development_server=True)
    entry = CatalogueEntry(name="live", uri=f"file://{released.pristine}")
    with pytest.raises(CatalogueError) as err:
        CatalogueResolver(settings).open(entry)
    assert err.value.reason == (
        "file:// catalogues cannot be used when this server requires approvals"
    )


# -- settings -------------------------------------------------------------


def test_require_approval_with_policy_off_is_refused(tmp_path, released, security):
    with pytest.raises(ValidationError, match="catalogue_policy is off"):
        _settings(tmp_path, released, security, catalogue_policy="off")


def test_require_approval_without_approvers_is_refused(tmp_path, released, security):
    with pytest.raises(ValidationError, match="no catalogue_approvers"):
        _settings(tmp_path, released, security, catalogue_approvers=[])


def test_require_approval_env_var_and_yaml_approvers(tmp_path: Path, security):
    config = tmp_path / "deployment.yaml"
    config.write_text(
        "catalogue_approvers:\n"
        "  - name: org-security\n"
        f"    public_key_file: {security[1]}\n"
        "    catalogues: [git+https://example.com/acme/eval-steps]\n"
    )
    settings = load_deployment_settings(
        {
            "GBSERVER_DEPLOYMENT_CONFIG": str(config),
            "GBSERVER_CATALOGUE_REQUIRE_APPROVAL": "true",
        }
    )
    assert settings.catalogue_require_approval is True
    assert settings.catalogue_approvers[0].catalogues == [
        "git+https://example.com/acme/eval-steps"
    ]
    assert load_deployment_settings({}).catalogue_require_approval is False
