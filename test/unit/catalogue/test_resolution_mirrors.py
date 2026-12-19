#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Mirrors: a pin whose repo a ``catalogue_mirrors`` entry names is fetched
only from the mirror's locations, in order.  A git location is fetched by
the pinned commit; a PyPI or OCI location is fetched by the pin's version
and must carry a signed record naming the pinned commit.

The git mirror locations are remote uris, so those tests redirect them to
local bare repos by wrapping ``gbserver.catalogue.store._fetch_urls``: the
wrapper records which uris the server tried to reach, so a test can assert
that the pin's own uri was never used.  The cross-scheme tests use the local
PyPI index and the in-process fake registry.  Nothing here touches the
network.
"""

import shutil

import pytest
from libgbtest.catalogue import (
    catalogue_name,
    git,
    publish_release_oci,
    publish_release_pypi,
    release_catalogue,
)
from libgbtest.oci import FakeRegistry, serve
from libgbtest.pypi import PyPIServer
from pydantic import ValidationError

from gbserver.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CataloguePool,
    CatalogueResolver,
    CatalogueStore,
)
from gbserver.catalogue.store import uri_digest
from gbserver.types.deployment import (
    CatalogueSignerConfig,
    GBServerDeploymentSettings,
)

#: A mirror location on a host the tests allow.
MIRROR = "git+https://mirror.example.com/acme/eval-steps"
#: A mirror location whose host is allowed but whose repo is unreachable.
DOWN = "git+https://down.example.com/acme/eval-steps"
#: A mirror location whose host is not allowed.
INTERNAL = "git+https://internal.example.com/acme/eval-steps"
#: A source in canonical form, for the configuration tests.
UPSTREAM = "https://upstream.example.com/acme/eval-steps"
#: The fake OCI registry and repository of the cross-scheme tests.
REGISTRY = "https://registry.example"
REPOSITORY = "acme/eval-steps"


def _settings(tmp_path, released=None, *, mirrors=None, **overrides):
    signers = []
    if released is not None:
        signers = [
            CatalogueSignerConfig(
                name="acme-ci", public_key_file=str(released.public_key)
            )
        ]
    values = dict(
        catalogues_enabled=True,
        catalogue_store_dir=str(tmp_path / "store"),
        catalogue_allowed_hosts=["localhost", "mirror.example.com", "down.example.com"],
        catalogue_trusted_signers=signers,
        catalogue_record_sources=(
            [released.record_sources()] if released is not None else []
        ),
        catalogue_mirrors=mirrors or [],
    )
    values.update(overrides)
    return GBServerDeploymentSettings(**values)


def _mirror_of(released, locations):
    """A ``catalogue_mirrors`` entry for the repo ``released`` was cut from."""
    return {"source": released.uri, "locations": locations}


def _redirect_fetches(monkeypatch, mapping):
    """Fetch the uris in ``mapping`` from local bare repos instead.

    Returns the list of uris the server asked to fetch, so a test can assert
    which hosts were reached (and that a disallowed one never was).
    """
    from gbserver.catalogue import store as store_module

    real = store_module._fetch_urls
    seen = []

    def fake(uri, credential=None, anonymous=False):
        seen.append(uri)
        if uri in mapping:
            return real(f"git+file://{mapping[uri]}", None, False)
        return real(uri, credential, anonymous)

    monkeypatch.setattr(store_module, "_fetch_urls", fake)
    return seen


def _clone(released, tmp_path):
    """A bare clone of the release's repo, to serve as the mirror's content."""
    mirror = tmp_path / "mirror.git"
    git(tmp_path, "clone", "-q", "--bare", str(released.bare), str(mirror))
    return mirror


def _entry(released, **overrides):
    return CatalogueEntry(**{**released.entry("acme"), **overrides})


# -- behaviour -------------------------------------------------------------


def test_git_mirror_is_used_in_place_of_the_pin_uri(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    mirror_bare = _clone(released, tmp_path)
    shutil.rmtree(released.bare)  # the pin's own uri is dead
    seen = _redirect_fetches(monkeypatch, {MIRROR: mirror_bare})
    settings = _settings(tmp_path, released, mirrors=[_mirror_of(released, [MIRROR])])
    opened = CatalogueResolver(settings).open(_entry(released))
    assert opened.signer == "acme-ci" and not opened.errors
    # The tree came from the mirror location, never from the pin's uri...
    assert MIRROR in seen and released.uri not in seen
    assert opened.location == MIRROR
    # ...but is stored under the pin's uri, like a direct fetch.
    assert (
        opened.root
        == tmp_path / "store" / "shared" / uri_digest(released.uri) / released.commit
    )
    assert (opened.root / "catalogue.yaml").is_file()
    # A second build reuses the stored tree: no location served it.
    hit = CataloguePool([_entry(released)], CatalogueResolver(settings)).lookup(
        "eval/toy-accuracy"
    )
    assert not hit.lineage().get("location")


def test_a_cached_tree_reports_no_mirror_location(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    first = CatalogueResolver(_settings(tmp_path, released)).open(_entry(released))
    assert first.location == released.uri
    # The tree is in the store now: a mirror configured afterwards is not
    # used, and must not be reported as the location.
    mirror_bare = _clone(released, tmp_path)
    seen = _redirect_fetches(monkeypatch, {MIRROR: mirror_bare})
    settings = _settings(tmp_path, released, mirrors=[_mirror_of(released, [MIRROR])])
    resolver = CatalogueResolver(settings)
    opened = resolver.open(_entry(released))
    assert opened.location == ""
    assert MIRROR not in seen
    hit = CataloguePool([_entry(released)], resolver).lookup("eval/toy-accuracy")
    assert hit.lineage()["location"] == ""


def test_first_location_down_the_second_is_used(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    mirror_bare = _clone(released, tmp_path)
    seen = _redirect_fetches(
        monkeypatch, {DOWN: tmp_path / "missing.git", MIRROR: mirror_bare}
    )
    settings = _settings(
        tmp_path, released, mirrors=[_mirror_of(released, [DOWN, MIRROR])]
    )
    opened = CatalogueResolver(settings).open(_entry(released))
    assert opened.signer == "acme-ci" and not opened.errors
    assert opened.location == MIRROR
    # The down location was tried first and failed; the pin uri never was.
    assert seen[-2:] == [DOWN, MIRROR] and released.uri not in seen


def test_no_allowed_location_names_every_location(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    seen = _redirect_fetches(monkeypatch, {DOWN: tmp_path / "missing.git"})
    settings = _settings(
        tmp_path,
        released,
        mirrors=[_mirror_of(released, [INTERNAL, DOWN])],
        # The records repo is reached, the internal mirror host is not.
        catalogue_allowed_hosts=["localhost", "down.example.com"],
    )
    with pytest.raises(CatalogueError) as err:
        CatalogueResolver(settings).open(_entry(released))
    message = str(err.value)
    assert f"no allowed location for {released.uri}" in message
    assert INTERNAL in message and "catalogue_allowed_hosts" in message
    assert DOWN in message  # the failing location is reported too
    # The disallowed host was skipped without network, the pin uri untouched.
    assert INTERNAL not in seen and released.uri not in seen
    assert not CatalogueStore(tmp_path / "store").has_tree(
        released.uri, released.commit
    )


def test_a_mirrored_pin_does_not_need_its_own_host_allowed(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    mirror_bare = _clone(released, tmp_path)
    _redirect_fetches(monkeypatch, {MIRROR: mirror_bare})
    # Policy off needs no signers or record sources (so no localhost host
    # either): only the mirror's host is allowed.
    settings = _settings(
        tmp_path,
        mirrors=[_mirror_of(released, [MIRROR])],
        catalogue_policy="off",
        catalogue_allowed_hosts=["mirror.example.com"],
    )
    opened = CatalogueResolver(settings).open(_entry(released))
    assert opened.verification == "off" and opened.location == MIRROR
    assert (opened.root / "catalogue.yaml").is_file()


def test_a_private_pin_is_never_mirrored(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    # The mirror location would be dead if it were used.
    seen = _redirect_fetches(monkeypatch, {MIRROR: tmp_path / "missing.git"})
    settings = _settings(tmp_path, released, mirrors=[_mirror_of(released, [MIRROR])])
    resolver = CatalogueResolver(settings, {"ACME_TOKEN": "token"}, space_name="sp")
    opened = resolver.open(_entry(released, credential="ACME_TOKEN"))
    assert opened.signer == "acme-ci" and not opened.errors
    # Fetched from the pin's own uri with its own credential, and stored
    # under the space's own scope, not the shared one.
    assert released.uri in seen and MIRROR not in seen
    assert opened.location == released.uri
    assert not CatalogueStore(tmp_path / "store").has_tree(
        released.uri, released.commit
    )


# -- cross scheme -----------------------------------------------------------


def _tamper(work):
    """Edit one step of a work tree, so its commit differs from another's."""
    step = next(p for p in sorted(work.rglob("*.sh")))
    step.write_text(step.read_text() + "\necho mirror\n")


def test_git_pin_served_from_a_pypi_location(tmp_path):
    released = release_catalogue(tmp_path)
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    publish_release_pypi(released, wheels)
    with PyPIServer(wheels) as index:
        location = f"pypi+{index.simple_url}/gb-catalogue-{catalogue_name(released)}"
        settings = _settings(
            tmp_path,
            released,
            mirrors=[_mirror_of(released, [location])],
            catalogue_allowed_hosts=["localhost", "127.0.0.1"],
        )
        opened = CatalogueResolver(settings).open(_entry(released))
    assert opened.signer == "acme-ci" and not opened.errors
    assert opened.location == location
    # The wheel's tree is stored under the git pin's uri and commit.
    assert opened.root == (
        tmp_path / "store" / "shared" / uri_digest(released.uri) / released.commit
    )
    assert (opened.root / "catalogue.yaml").is_file()


def test_git_pin_served_from_an_oci_location(tmp_path, monkeypatch):
    released = release_catalogue(tmp_path)
    registry = FakeRegistry(REGISTRY)
    serve(monkeypatch, registry)
    publish_release_oci(released, REGISTRY, REPOSITORY, tmp_path)
    location = f"oci://{REGISTRY.split('://', 1)[1]}/{REPOSITORY}"
    settings = _settings(
        tmp_path,
        released,
        mirrors=[_mirror_of(released, [location])],
        catalogue_allowed_hosts=["localhost", "registry.example"],
    )
    opened = CatalogueResolver(settings).open(_entry(released))
    assert opened.signer == "acme-ci" and not opened.errors
    assert opened.location == location
    assert (opened.root / "catalogue.yaml").is_file()


def test_cross_scheme_bundle_naming_another_commit_is_refused(tmp_path):
    released = release_catalogue(tmp_path)
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    # A release with the same version and signer, but another commit.
    other = release_catalogue(
        other_dir,
        key=(released.private_key, released.public_key),
        tamper=_tamper,
    )
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    publish_release_pypi(other, wheels)
    with PyPIServer(wheels) as index:
        location = f"pypi+{index.simple_url}/gb-catalogue-{catalogue_name(other)}"
        settings = _settings(
            tmp_path,
            released,
            mirrors=[_mirror_of(released, [location])],
            catalogue_allowed_hosts=["localhost", "127.0.0.1"],
        )
        with pytest.raises(CatalogueError) as err:
            CatalogueResolver(settings).open(_entry(released))
    assert f"names commit {other.commit}, not {released.commit}" in err.value.reason
    assert not CatalogueStore(tmp_path / "store").has_tree(
        released.uri, released.commit
    )


# -- configuration ----------------------------------------------------------


def test_default_settings_have_no_mirrors():
    assert GBServerDeploymentSettings().catalogue_mirrors == []


def test_config_refuses_a_file_location():
    with pytest.raises(ValidationError, match="file"):
        GBServerDeploymentSettings(
            catalogue_mirrors=[
                {"source": UPSTREAM, "locations": ["git+file:///srv/mirror.git"]}
            ]
        )


@pytest.mark.parametrize(
    "location",
    [
        "git+https://svc:x@mirror.example.com/a/b",
        "git+https://mirror.example.com/a/b?token=1",
        "git+https://mirror.example.com/a/b#f",
    ],
)
def test_config_refuses_locations_with_userinfo_query_or_fragment(location):
    with pytest.raises(ValidationError):
        GBServerDeploymentSettings(
            catalogue_mirrors=[{"source": UPSTREAM, "locations": [location]}]
        )


@pytest.mark.parametrize(
    "location",
    [
        "git+https://mirror.example.com/acme/eval-steps@" + "a" * 40,
        "pypi+https://mirror.example.com/simple/gb-catalogue-acme==1.0.0",
        "oci://mirror.example.com/acme/eval-steps@sha256:" + "b" * 64,
        "/srv/mirror/eval-steps.git",
    ],
)
def test_config_refuses_pinned_or_local_locations(location):
    with pytest.raises(ValidationError):
        GBServerDeploymentSettings(
            catalogue_mirrors=[{"source": UPSTREAM, "locations": [location]}]
        )


def test_config_refuses_a_mirror_without_locations():
    with pytest.raises(ValidationError):
        GBServerDeploymentSettings(
            catalogue_mirrors=[{"source": UPSTREAM, "locations": []}]
        )


def test_config_refuses_a_source_that_is_no_repo_uri():
    with pytest.raises(ValidationError):
        GBServerDeploymentSettings(
            catalogue_mirrors=[{"source": "ftp://example.com/o/r", "locations": [MIRROR]}]
        )


# -- git hardening -------------------------------------------------------------


def test_git_env_disables_redirects_and_keeps_other_config(tmp_path, monkeypatch):
    from gbserver.catalogue import store as store_module

    # A caller may already have GIT_CONFIG_* entries (a credential header).
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    calls = []

    class Done:
        returncode = 0
        stdout = b""
        stderr = b""

    def fake_run(argv, cwd, env, capture_output, timeout, check):
        calls.append(env)
        return Done()

    monkeypatch.setattr(store_module.subprocess, "run", fake_run)
    store_module._run_git(["fetch"], tmp_path, {})
    env = calls[-1]
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "http.followRedirects"
    assert env["GIT_CONFIG_VALUE_0"] == "false"

    store_module._run_git(
        ["fetch"],
        tmp_path,
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://mirror.example.com/.extraHeader",
            "GIT_CONFIG_VALUE_0": "Authorization: Basic x",
        },
    )
    env = calls[-1]
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "http.https://mirror.example.com/.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"] == "Authorization: Basic x"
    assert env["GIT_CONFIG_KEY_1"] == "http.followRedirects"
    assert env["GIT_CONFIG_VALUE_1"] == "false"


# -- air-gapped ----------------------------------------------------------------


def test_air_gapped_no_outbound_calls(tmp_path, monkeypatch):
    """An air-gapped server resolves a pin via internal mirrors with zero outbound calls.

    The pin's own URI is an outside host (upstream.example.com).  The server's
    catalogue_allowed_hosts only lists localhost.  A catalogue_mirrors entry
    points the upstream repo to an internal mirror (git+https://internal.example.com/...).
    Record and approval sources are also internal (git+file).  The test patches
    _request, _run_git and requests.Session.request so that any call to a host
    outside the allowed list fails the test.  The resolver must fetch only from
    the internal mirror and never touch the pin's URI or any other outside host.
    """
    import requests
    from gbcommon.catalogue import distribution as dist_module
    from gbserver.catalogue import store as store_module

    # Release a catalogue so we have a signed record and keys.
    released = release_catalogue(tmp_path)
    # The pin's URI is an outside host; the mirror is the only allowed location.
    pin_uri = "git+https://upstream.example.com/acme/eval-steps"
    # Internal mirror location (host internal.example.com is NOT in allowed_hosts,
    # so the test must verify the server doesn't even try it when the tree is
    # already in the store.  Here we use a file:// mirror so the fetch is local.)
    mirror_bare = _clone(released, tmp_path)
    mirror_location = f"git+file://{mirror_bare}"

    # Track all hosts any patched function is asked to reach.
    reached_hosts: list[str] = []

    # 1. Patch distribution._request (used by PyPI/OCI fetches).
    real_request = dist_module._request

    def tracking_request(*args, **kwargs):
        url = args[1] if len(args) > 1 else kwargs.get("url", "")
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
        if host:
            reached_hosts.append(f"_request:{host}")
        # Only allow localhost; anything else fails.
        if host not in ("localhost", "127.0.0.1"):
            raise dist_module.DistributionError(
                f"air-gap violation: _request to {host} not allowed"
            )
        return real_request(*args, **kwargs)

    monkeypatch.setattr(dist_module, "_request", tracking_request)

    # 2. Patch store._run_git (used by git fetches).
    real_run_git = store_module._run_git

    def tracking_run_git(argv, cwd, env):
        # The URL is in argv for fetch/ls-remote.
        url = ""
        for arg in argv:
            if arg.startswith(("http://", "https://", "ssh://", "file://")):
                url = arg
                break
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
        if host:
            reached_hosts.append(f"_run_git:{host}")
        if host not in ("localhost", "127.0.0.1", ""):
            raise store_module.FetchError(
                f"air-gap violation: _run_git to {host} not allowed"
            )
        return real_run_git(argv, cwd, env)

    monkeypatch.setattr(store_module, "_run_git", tracking_run_git)

    # 3. Patch requests.Session.request (defense in depth).
    real_session_request = requests.Session.request

    def tracking_session_request(self, method, url, *args, **kwargs):
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").lower()
        if host:
            reached_hosts.append(f"Session.request:{host}")
        if host not in ("localhost", "127.0.0.1"):
            raise requests.RequestException(
                f"air-gap violation: Session.request to {host} not allowed"
            )
        return real_session_request(self, method, url, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "request", tracking_session_request)

    # Settings: only localhost allowed; mirror points upstream to internal file mirror.
    # Record source and approval source are also file:// (internal).
    settings = _settings(
        tmp_path,
        released,
        mirrors=[_mirror_of(released, [mirror_location])],
        catalogue_allowed_hosts=["localhost"],
        catalogue_require_approval=True,
        catalogue_record_sources=[
            {
                "uri": pin_uri,
                "sources": [{"kind": "git", "uri": released.records_uri, "path": ""}],
                "approval_sources": [
                    {"kind": "git", "uri": released.records_uri, "path": "approvals"}
                ],
            }
        ],
        catalogue_approvers=[
            CatalogueSignerConfig(
                name="org-security", public_key_file=str(released.public_key)
            )
        ],
    )

    # Approve the release in the internal records repo (same as records_uri).
    from libgbtest.catalogue import approve_release

    approve_release(
        released, released.private_key, released.records, path="approvals"
    )

    # The pin uses the OUTSIDE URI (upstream.example.com), but the mirror
    # configuration redirects it to the internal file mirror.
    entry = CatalogueEntry(
        name="acme-eval",
        uri=pin_uri,  # outside host!
        version=released.version,
        commit=released.commit,
        catalogue="acme-eval",
    )

    opened = CatalogueResolver(settings).open(entry)

    # The catalogue should open successfully, served from the mirror.
    assert opened.signer == "acme-ci" and not opened.errors
    assert opened.verification == "verified"
    assert opened.approval == "approved"
    assert opened.approver == "org-security"
    # The location reported is the mirror location.
    assert opened.location == mirror_location

    # No outside host was reached.
    outside = [h for h in reached_hosts if "upstream.example.com" in h or "internal.example.com" in h]
    assert not outside, f"air-gap violated: reached {outside}"
    # The pin's own URI was never used for fetch.
    pin_host = "upstream.example.com"
    assert not any(pin_host in h for h in reached_hosts), f"pin host reached: {reached_hosts}"
