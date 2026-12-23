#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Python-package and OCI-artifact channels for step releases and channel indexes.

A step release is the step's tree (its directory plus the shared files it
declares, at their repository-relative paths) plus the canonical JSON of its
signed release record and the base64 signature over those bytes.  A channel
index is the channel repository's tree, whose ``channel.yaml.sig`` the server
verifies as usual.  Servers that cannot reach git obtain the same things from
a Python package index or an OCI registry and then verify them with
:func:`gbcommon.catalogue.steprelease.verify_step_release` (steps) or
:func:`gbcommon.catalogue.channel.verify_channel_index` (indexes).

Both channels are transport only.  Building an archive never executes code,
and unpacking one only extracts regular files: absolute paths, ``..``
components, symbolic links, hard links and device nodes are rejected before
anything is written.  No function has a default index or registry, and a
loopback host, plain HTTP included, is accepted only when the configured
base is loopback.

Proxies and CA bundles come from the environment (``HTTP_PROXY``,
``HTTPS_PROXY``, ``NO_PROXY``, ``REQUESTS_CA_BUNDLE`` and ``SSL_CERT_FILE``);
``~/.netrc`` credentials are never used.  Credentials come only from an
:class:`HttpAccess`, go only to the service the caller named, and are dropped
when a redirect leaves it.  Nothing here publishes to a public index or
registry (see :func:`_refuse_public_target`).
"""

from __future__ import annotations

import base64
import csv
import fnmatch
import gzip
import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import stat
import tarfile
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)

import requests
from urllib3.exceptions import HTTPError as Urllib3HTTPError
from urllib3.util import parse_url

from gbcommon.catalogue.contenthash import DEFAULT_EXCLUDES
from gbcommon.catalogue.steprelease import StepReleaseRecord

HTTP_TIMEOUT = 30
_MAX_REDIRECTS = 3

MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"

# A step release artifact: the step tree, the signed record and the signature.
STEP_ARTIFACT_TYPE = "application/vnd.granite-build.step.v1"
STEP_CONFIG_MEDIA_TYPE = "application/vnd.granite-build.step.config.v1+json"
STEP_TREE_MEDIA_TYPE = "application/vnd.granite-build.step.tree.v1.tar+gzip"
STEP_RECORD_MEDIA_TYPE = "application/vnd.granite-build.step.release.v1+json"
STEP_SIGNATURE_MEDIA_TYPE = "application/vnd.granite-build.step.signature.v1"

# A channel index artifact: the channel repository's tree alone; the index
# signature it carries (``channel.yaml.sig``) is verified like git's.
CHANNEL_ARTIFACT_TYPE = "application/vnd.granite-build.channel.v1"
CHANNEL_CONFIG_MEDIA_TYPE = "application/vnd.granite-build.channel.config.v1+json"
CHANNEL_TREE_MEDIA_TYPE = "application/vnd.granite-build.channel.tree.v1.tar+gzip"

# Upper bounds for bodies read whole: manifests (the OCI distribution spec
# asks registries to accept at least 4 MiB) and tokens.
MANIFEST_LIMIT = 4 * 1024 * 1024
_TOKEN_LIMIT = 64 * 1024

# Absolute caps on the bodies a fetch buffers before any signature or hash
# check runs: a simple-index page, a wheel and an OCI blob.  The actors who
# can trigger a fetch — a mirror, an index or a registry — are exactly the
# actors the copy verification defends against, and verification protects
# correctness, not availability: without the caps, a hostile server can
# make the process buffer (and then extract) an arbitrarily large body by
# declaring or serving one.  A step tree is code, not a model, so none of
# these legitimately approaches the caps; a blob's fetch takes the lesser
# of its descriptor's declared size and BLOB_LIMIT, so a self-declared size
# cannot bound the buffer.
SIMPLE_PAGE_LIMIT = 16 * 1024 * 1024
WHEEL_LIMIT = 256 * 1024 * 1024
BLOB_LIMIT = 256 * 1024 * 1024
_READ_CHUNK = 64 * 1024

#: The tag a channel index artifact is published under (a moving tag, like a
#: git branch tip; the index signature is what authenticates the content).
CHANNEL_INDEX_TAG = "index"

# Public indexes and registries.  Publishing commands refuse these hosts and
# their subdomains, so a test or a demo cannot push a release to them.
PUBLIC_SERVICES = (
    "pypi.org",
    "upload.pypi.org",
    "test.pypi.org",
    "files.pythonhosted.org",
    "docker.io",
    "registry-1.docker.io",
    "index.docker.io",
    "ghcr.io",
    "quay.io",
    "gcr.io",
    "public.ecr.aws",
    "mcr.microsoft.com",
)

_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1"})
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
_REPOSITORY_SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SEMVER_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
_WHEEL_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
#: The files a packaged channel repository carries from its root.  A channel
#: package never carries anything else: not git metadata, not the
#: maintainer's private keys, not the server's offered-versions state, and
#: not any other file a maintainer left in the directory.
_CHANNEL_ROOT_FILES = ("channel.yaml", "channel.yaml.sig")
_CHANNEL_DOCUMENTATION = ("README*", "LICENSE*")


class DistributionError(ValueError):
    """Raised when a release cannot be packaged, published, fetched or unpacked."""


@dataclass(frozen=True)
class StepBundle:
    """The three parts of a step release, as transported by either channel.

    Attributes:
        tree: Directory holding the step's tree: the step directory and the
            shared files it declares, at their repository-relative paths, so
            ``verify_step_release`` can check it as a repository root.
        record_json: The exact bytes that were signed.
        signature: The base64 encoded signature over ``record_json``.
    """

    tree: Path
    record_json: bytes
    signature: str


@dataclass(frozen=True)
class _TreeFile:
    """A regular file in a packaged tree."""

    relative_path: str
    source: Path
    mode: int
    size: int


@dataclass(frozen=True)
class HttpAccess:
    """Credentials and host limits for the HTTP requests of one channel.

    Credentials are sent only to the service a function was given (the index
    or registry), never to a host a redirect or a link leads to.  A ``Basic``
    challenge is answered with ``username`` and ``password``.  An OCI
    ``Bearer`` challenge is answered by fetching a token from the challenge's
    realm, with basic auth when ``username`` is set and anonymously
    otherwise; ``bearer`` is never sent to a realm.  A non-empty ``bearer``
    is sent with the first request to the service.

    Attributes:
        username: Basic-auth user name.
        password: Basic-auth password.
        bearer: A token sent as ``Authorization: Bearer``.
        allowed_hosts: When set, every host contacted (the service, redirect
            targets, wheel download hosts and token realms) must be in it.
        realm_hosts: When set, a ``Bearer`` challenge's token realm must be
            on one of these hosts (for credentials that must not leave the
            service, such as a space's own secret).
    """

    username: str = ""
    password: str = field(default="", repr=False)
    bearer: str = field(default="", repr=False)
    allowed_hosts: frozenset[str] | None = None
    realm_hosts: frozenset[str] | None = None
    # Registry tokens obtained from a Bearer challenge, keyed by service and
    # scope.  Excluded from comparison, hashing and repr.
    _tokens: dict[tuple[str, str], str] = field(
        default_factory=dict, compare=False, hash=False, repr=False
    )

    def __post_init__(self) -> None:
        if self.allowed_hosts is not None:
            object.__setattr__(
                self,
                "allowed_hosts",
                frozenset(host.lower() for host in self.allowed_hosts),
            )
        if self.realm_hosts is not None:
            object.__setattr__(
                self,
                "realm_hosts",
                frozenset(host.lower() for host in self.realm_hosts),
            )


# ---------------------------------------------------------------------------
# URLs and HTTP


def _target(url: str) -> tuple[str, str, int | None]:
    """Return the scheme, host and port that ``requests`` would connect to.

    The URL is prepared the way :mod:`requests` prepares it and parsed with
    :func:`urllib3.util.parse_url`, the parser that picks the connection.
    :func:`urllib.parse.urlsplit` can name a different host for the same
    string (for example around a backslash), so every host decision in this
    module goes through this function.

    Raises:
        DistributionError: If ``requests`` cannot prepare the URL.
    """
    try:
        prepared = requests.Request("GET", url).prepare().url or ""
        parsed = parse_url(prepared)
    except (requests.RequestException, ValueError, Urllib3HTTPError) as exc:
        raise DistributionError(f"invalid URL {url!r}: {exc}") from exc
    scheme = (parsed.scheme or "").lower()
    host = (parsed.host or "").lower().strip("[]").rstrip(".")
    return scheme, host, parsed.port or _default_port(scheme)


def _validate_url(url: str, *, allow_loopback: bool = False) -> str:
    """Return ``url`` if it is HTTPS or an allowed plain-HTTP local URL.

    A loopback host is allowed only when the configured base the URL was
    derived from is itself loopback, so a link or redirect supplied by a
    remote index or registry cannot reach a service on the server's own
    host.

    Args:
        url: The URL to check.
        allow_loopback: Whether the configured base is a loopback host.

    Returns:
        The URL unchanged.

    Raises:
        DistributionError: If the URL holds a backslash, whitespace or a
        control character, carries user information, has no host, uses a scheme other than
        HTTP(S), names a loopback host the base does not allow, or uses
        plain HTTP for a non-local host.
    """
    if not isinstance(url, str) or not url:
        raise DistributionError("a target URL is required")
    if any(
        char == "\\" or char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F
        for char in url
    ):
        raise DistributionError(
            f"refusing URL {url!r}: backslashes, whitespace and control "
            "characters are not allowed"
        )
    try:
        has_userinfo = "@" in urlsplit(url).netloc
    except ValueError as exc:
        raise DistributionError(f"invalid URL {url!r}: {exc}") from exc
    if has_userinfo:
        raise DistributionError(
            f"refusing URL {url!r}: user information is not allowed in a URL"
        )
    scheme, host, _port = _target(url)
    if _is_loopback_host(host) and not allow_loopback:
        raise DistributionError(
            f"refusing URL {url!r}: a loopback host is allowed only when "
            "the configured base is loopback"
        )
    if scheme == "https" and host:
        return url
    if scheme == "http" and host in _LOCAL_HTTP_HOSTS:
        return url
    raise DistributionError(
        f"refusing URL {url!r}: plain HTTP is only allowed for localhost "
        "and 127.0.0.1"
    )


def _loopback_base(url: str) -> bool:
    """Return whether ``url`` names a loopback host."""
    return _is_loopback_host(_url_host(url))


def _is_loopback_host(host: str) -> bool:
    """Return whether ``host`` is ``localhost`` or an address of this machine.

    The unspecified addresses ``0.0.0.0`` and ``::`` connect to it too.
    """
    if host.rstrip(".") == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return any(a.is_loopback or a.is_unspecified for a in (address, mapped) if a)


def _url_host(url: str) -> str:
    """Return the lower-cased host ``requests`` would connect to, or ``""``."""
    try:
        return _target(url)[1]
    except DistributionError:
        return ""


def _refuse_public_target(url: str) -> None:
    """Refuse a publishing destination on a public index or registry.

    Args:
        url: The upload URL or registry base URL.

    Raises:
        DistributionError: If the URL's host is one of
            :data:`PUBLIC_SERVICES` or a subdomain of one.
    """
    if not isinstance(url, str):
        return
    host = _url_host(url.strip())
    for service in PUBLIC_SERVICES:
        if host == service or host.endswith(f".{service}"):
            raise DistributionError(f"refusing to publish to public service {host}")


def _check_host(access: HttpAccess, url: str, what: str) -> None:
    """Refuse ``url`` when ``access`` limits hosts and its host is not listed."""
    if access.allowed_hosts is None:
        return
    host = _url_host(url)
    if host not in access.allowed_hosts:
        raise DistributionError(f"{what} {host or '(none)'} is not allowed")


def _service_key(url: str) -> str:
    """Return ``scheme://host:port`` for ``url``, the key of cached tokens."""
    try:
        scheme, host, port = _target(url)
    except DistributionError:
        return ""
    return f"{scheme}://{host}:{port}"


def _basic_authorization(access: HttpAccess) -> str:
    """Return the ``Authorization`` value for basic auth."""
    raw = f"{access.username}:{access.password}".encode("utf-8")
    return f"Basic {base64.b64encode(raw).decode('ascii')}"


_CHALLENGE_SCHEME_RE = re.compile(r"\s*([A-Za-z][A-Za-z0-9._~+/-]*)(?:\s+|$)")
_CHALLENGE_PARAM_RE = re.compile(
    r'\s*([A-Za-z0-9_.-]+)\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^\s,]*))\s*(?:,|$)'
)


def _parse_challenge(header: str) -> tuple[str, dict[str, str]]:
    """Parse the first challenge of a ``WWW-Authenticate`` header.

    Returns:
        The lower-cased scheme and its parameters; ``("", {})`` when the
        header cannot be parsed.
    """
    match = _CHALLENGE_SCHEME_RE.match(header or "")
    if not match:
        return "", {}
    scheme = match.group(1).lower()
    params: dict[str, str] = {}
    rest = header[match.end() :]
    position = 0
    while position < len(rest):
        param = _CHALLENGE_PARAM_RE.match(rest, position)
        if not param or param.end() == position:
            break
        quoted, bare = param.group(2), param.group(3)
        if quoted is not None:
            value = re.sub(r"\\(.)", r"\1", quoted)
        else:
            value = bare or ""
        params[param.group(1).lower()] = value
        position = param.end()
    return scheme, params


def _no_netrc_auth(request: Any) -> Any:
    """Return ``request`` unchanged, keeping ``requests`` out of ``~/.netrc``.

    ``Session.prepare_request`` only skips its netrc lookup when the request
    auth is truthy, so an explicit ``auth=None`` is not enough.
    """
    return request


def _ignore_redirects(*args: Any, **kwargs: Any) -> Any:
    """Return an empty redirect iterator.

    ``Session.send`` resolves a redirect even when ``allow_redirects`` is
    false, to populate ``Response.next``.  That would consult ``~/.netrc`` and
    could fail on a malformed ``Location`` before :func:`_request` gets to
    validate it, so redirects are resolved only in :func:`_request`.
    """
    return iter(())


def _send(
    method: str,
    url: str,
    *,
    origin: str,
    authorization: str,
    access: HttpAccess,
    follow_redirects: bool,
    headers: dict[str, str],
    kwargs: dict[str, Any],
    max_bytes: int | None = None,
    allow_loopback: bool = False,
) -> tuple[requests.Response, str]:
    """Send one request, following redirects when asked.

    ``authorization`` is sent only while the URL belongs to the same service
    as ``origin``.  With ``max_bytes``, the final body is streamed and the
    request fails as soon as it exceeds that many bytes.  ``allow_loopback``
    is passed to :func:`_validate_url` for each redirect target.

    Returns:
        The final response and the URL it came from.
    """
    try:
        with requests.Session() as session:
            # Keep proxy and CA bundle configuration from the environment.
            # Redirects are resolved manually below, so disable requests'
            # resolver: it would consult ~/.netrc and could choke on a
            # malformed Location before we validate it.
            session.trust_env = True
            session.resolve_redirects = _ignore_redirects  # type: ignore[method-assign]
            for redirect in range(_MAX_REDIRECTS + 1):
                hop_headers = dict(headers)
                if authorization and _same_service(origin, url):
                    hop_headers["Authorization"] = authorization
                response = session.request(
                    method,
                    url,
                    headers=hop_headers,
                    stream=max_bytes is not None,
                    **kwargs,
                )
                if not 300 <= response.status_code < 400:
                    if max_bytes is not None:
                        _read_limited(response, max_bytes, method, url)
                    break
                response.close()
                location = response.headers.get("Location", "")
                if not follow_redirects:
                    raise DistributionError(
                        f"{method} {url}: unexpected redirect to {location!r}"
                    )
                if not location:
                    raise DistributionError(
                        f"{method} {url}: redirect without a Location header"
                    )
                if redirect == _MAX_REDIRECTS:
                    raise DistributionError(
                        f"{method} {url}: more than {_MAX_REDIRECTS} redirects"
                    )
                try:
                    url = urljoin(url, location)
                except ValueError as exc:
                    raise DistributionError(
                        f"{method} {url}: invalid redirect location "
                        f"{location!r}: {exc}"
                    ) from exc
                _validate_url(url, allow_loopback=allow_loopback)
                _check_host(access, url, "redirect to host")
    except requests.RequestException as exc:
        raise DistributionError(f"{method} {url} failed: {exc}") from exc
    return response, url


def _read_limited(
    response: requests.Response, max_bytes: int, method: str, url: str
) -> None:
    """Read a streamed body, stopping once it exceeds ``max_bytes``."""
    chunks: list[bytes] = []
    total = 0
    try:
        for chunk in response.iter_content(chunk_size=_READ_CHUNK):
            total += len(chunk)
            if total > max_bytes:
                raise DistributionError(
                    f"{method} {url}: response is larger than {max_bytes} bytes"
                )
            chunks.append(chunk)
    finally:
        if total > max_bytes:
            response.close()
    response._content = b"".join(chunks)
    response._content_consumed = True


def _fetch_token(
    realm: str,
    service: str,
    scope: str,
    access: HttpAccess,
    allow_loopback: bool = False,
) -> str:
    """Fetch a registry token from a ``Bearer`` challenge's realm.

    Raises:
        DistributionError: If the realm is not an allowed URL, the token
            service refuses the request, or the response holds no token.
    """
    try:
        _validate_url(realm, allow_loopback=allow_loopback)
    except DistributionError as exc:
        raise DistributionError(f"invalid token realm: {exc}") from exc
    _check_host(access, realm, "token realm host")
    if access.realm_hosts is not None:
        realm_host = _url_host(realm)
        if realm_host not in access.realm_hosts:
            raise DistributionError(
                f"token realm host {realm_host or '(none)'} is not the service's "
                "host; the credential is not sent there"
            )
    parts = urlsplit(realm)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if service:
        query.append(("service", service))
    if scope:
        query.append(("scope", scope))
    url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))
    # A static bearer is never sent to a realm: the realm may be another
    # host, and the token was issued for the registry.
    authorization = _basic_authorization(access) if access.username else ""
    response, _final = _send(
        "GET",
        url,
        origin=url,
        authorization=authorization,
        access=access,
        follow_redirects=False,
        headers={},
        kwargs={
            "timeout": HTTP_TIMEOUT,
            "allow_redirects": False,
            "auth": _no_netrc_auth,
        },
        max_bytes=_TOKEN_LIMIT,
        allow_loopback=allow_loopback,
    )
    host = _url_host(url)
    if response.status_code != 200:
        # The body is not echoed: a token service may reflect credentials.
        raise DistributionError(
            f"token request to {host} failed: HTTP {response.status_code}"
        )
    try:
        body = json.loads(response.content)
    except ValueError as exc:
        raise DistributionError(f"token response from {host} is not JSON") from exc
    token = None
    if isinstance(body, dict):
        token = body.get("token") or body.get("access_token")
    if not isinstance(token, str) or not token:
        raise DistributionError(f"token response from {host} holds no token")
    return token


def _answer_challenge(
    response: requests.Response,
    access: HttpAccess,
    origin: str,
    scope: str,
    answered: set[str],
    allow_loopback: bool = False,
) -> str:
    """Return a new ``Authorization`` value for a 401, or ``""`` to give up.

    Each challenge scheme is answered at most once per request.
    """
    scheme, params = _parse_challenge(response.headers.get("WWW-Authenticate", ""))
    if scheme == "bearer" and "bearer" not in answered and params.get("realm"):
        answered.add("bearer")
        token_scope = scope or params.get("scope", "")
        token = _fetch_token(
            params["realm"],
            params.get("service", ""),
            token_scope,
            access,
            allow_loopback,
        )
        access._tokens[(_service_key(origin), token_scope)] = token
        return f"Bearer {token}"
    if scheme == "basic" and "basic" not in answered and access.username:
        answered.add("basic")
        return _basic_authorization(access)
    return ""


def _request(
    method: str,
    url: str,
    *,
    allowed: Sequence[int] = (200,),
    follow_redirects: bool = False,
    access: HttpAccess | None = None,
    scope: str = "",
    credential_origin: str = "",
    preemptive_basic: bool = False,
    max_bytes: int | None = None,
    **kwargs: Any,
) -> requests.Response:
    """Make one HTTP request with a timeout, rejecting redirects by default.

    Proxies and CA bundles come from the environment.  Every request carries
    an explicit ``auth`` so ``~/.netrc`` is never consulted; credentials are
    set as an ``Authorization`` header, and only for the credential origin's
    service.  A 401 from that service is answered once per challenge scheme
    (see :class:`HttpAccess`).

    Args:
        method: HTTP method.
        url: Target URL; validated by :func:`_validate_url`.
        allowed: HTTP status codes that are not errors for this call.
        follow_redirects: Follow up to :data:`_MAX_REDIRECTS` redirects, after
            validating each ``Location`` with :func:`_validate_url`.
        access: Credentials and host limits; anonymous when omitted.
        scope: OCI token scope, e.g. ``repository:acme/eval:pull``.
        credential_origin: The URL whose service receives credentials;
            defaults to ``url``.
        preemptive_basic: Send basic auth with the first request.
        max_bytes: Stream the body and fail once it exceeds this many bytes.
        kwargs: Passed to :meth:`requests.Session.request`.

    Returns:
        The final response.

    Raises:
        DistributionError: On a URL policy violation, a host that ``access``
            does not allow, a transport error, a refused or invalid redirect,
            too many redirects, or a status code outside ``allowed``.
    """
    access = access if access is not None else HttpAccess()
    origin = credential_origin or url
    # A loopback URL is allowed only when the configured base it came from
    # (the credential origin) is itself loopback.
    allow_loopback = _loopback_base(origin)
    _validate_url(url, allow_loopback=allow_loopback)
    _check_host(access, url, "host")
    kwargs.setdefault("timeout", HTTP_TIMEOUT)
    kwargs.setdefault("allow_redirects", False)
    # Credentials travel only as the Authorization header set by _send.
    kwargs["auth"] = _no_netrc_auth
    headers = dict(kwargs.pop("headers", None) or {})

    answered: set[str] = set()
    authorization = ""
    cached = access._tokens.get((_service_key(origin), scope))
    if cached:
        authorization = f"Bearer {cached}"
    elif access.bearer:
        authorization = f"Bearer {access.bearer}"
    elif preemptive_basic and access.username:
        authorization = _basic_authorization(access)
        answered.add("basic")

    while True:
        response, final_url = _send(
            method,
            url,
            origin=origin,
            authorization=authorization,
            access=access,
            follow_redirects=follow_redirects,
            headers=headers,
            kwargs=kwargs,
            max_bytes=max_bytes,
            allow_loopback=allow_loopback,
        )
        if response.status_code == 401 and _same_service(origin, final_url):
            authorization = _answer_challenge(
                response, access, origin, scope, answered, allow_loopback
            )
            if authorization:
                continue
        break
    if response.status_code not in allowed:
        # The body is not echoed: the remote service controls it and may
        # reflect credentials or internal detail.
        raise DistributionError(f"{method} {final_url}: HTTP {response.status_code}")
    return response


def _registry_base(registry: str) -> str:
    """Validate a registry base URL and strip an optional ``/v2`` suffix."""
    if not isinstance(registry, str) or not registry.strip():
        raise DistributionError("a registry URL is required")
    # The registry base is the configured base, so a loopback registry is
    # allowed here; every URL derived from it is checked against it.
    url = _validate_url(registry.strip(), allow_loopback=True).rstrip("/")
    parts = urlsplit(url)
    if parts.query or parts.fragment:
        raise DistributionError(f"registry URL must not have a query: {registry!r}")
    if parts.path.endswith("/v2"):
        url = url[: -len("/v2")]
    return url.rstrip("/")


def _repository_path(repository: str) -> str:
    """Validate and URL-quote an OCI repository path."""
    if not isinstance(repository, str) or not repository:
        raise DistributionError("an OCI repository is required")
    if repository.startswith("/") or repository.endswith("/"):
        raise DistributionError(f"invalid OCI repository {repository!r}")
    segments = repository.split("/")
    if any(not _REPOSITORY_SEGMENT_RE.fullmatch(segment) for segment in segments):
        raise DistributionError(f"invalid OCI repository {repository!r}")
    return "/".join(quote(segment, safe="._-") for segment in segments)


def _reference_path(reference: str) -> str:
    """Validate an OCI tag or digest reference for use in a URL path."""
    if not isinstance(reference, str) or not reference:
        raise DistributionError("an OCI tag or digest reference is required")
    if _DIGEST_RE.fullmatch(reference) or _TAG_RE.fullmatch(reference):
        return reference
    raise DistributionError(f"invalid OCI reference {reference!r}")


def _tag_path(tag: str) -> str:
    """Validate an OCI tag for use in a URL path."""
    if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
        raise DistributionError(f"invalid OCI tag {tag!r}")
    return tag


def _same_service(base: str, url: str) -> bool:
    """Return whether ``url`` names the same service as ``base``.

    Local registries are often reached interchangeably as ``localhost`` and
    ``127.0.0.1``; those are treated as the same host.  Anything else must
    match scheme, host and port exactly, so an upload location cannot send
    release content to a third party.
    """
    try:
        left_scheme, left_host, left_port = _target(base)
        right_scheme, right_host, right_port = _target(url)
    except DistributionError:
        return False
    if left_scheme != right_scheme or left_port != right_port:
        return False
    if not left_host:
        return False
    if left_host == right_host:
        return True
    return left_host in _LOCAL_HTTP_HOSTS and right_host in _LOCAL_HTTP_HOSTS


def _default_port(scheme: str) -> int | None:
    """Return the default port for an HTTP(S) scheme."""
    return {"http": 80, "https": 443}.get(scheme)


def _upload_url(base: str, location: str, digest: str) -> str:
    """Build the PUT URL for a monolithic blob upload."""
    url = urljoin(f"{base}/", location)
    _validate_url(url, allow_loopback=_loopback_base(base))
    if not _same_service(base, url):
        raise DistributionError(
            f"registry upload location {url!r} does not belong to {base!r}"
        )
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["digest"] = digest
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


# ---------------------------------------------------------------------------
# Trees


def _is_default_excluded(name: str) -> bool:
    """Return whether a path component matches a default exclude pattern."""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in DEFAULT_EXCLUDES)


def _collect_tree(
    root: Path,
    include: Sequence[str],
    root_excluded: frozenset[str] = frozenset(),
) -> tuple[list[str], list[_TreeFile]]:
    """Collect the directories and regular files of a packaged tree.

    Only the paths in ``include`` (relative to ``root``, each a file or a
    directory) are packaged, at their ``root``-relative paths, so a step
    archive carries the step directory and its shared files exactly where the
    repository holds them.  ``.git`` is skipped at any depth,
    :data:`contenthash.DEFAULT_EXCLUDES` patterns apply at any depth, and the
    names in ``root_excluded`` are skipped at the root (a channel
    repository's private ``.keys/``).  Links and special files are rejected:
    an archive that contains them could not be unpacked by this module.

    Args:
        root: The repository (or channel repository) root directory.
        include: The root-relative paths to package; ``""`` packages the
            whole tree under ``root``.
        root_excluded: Names never packaged from ``root`` itself.

    Returns:
        Sorted directory paths and sorted regular-file entries.

    Raises:
        DistributionError: If ``root`` is not a directory, an included path
            is invalid or missing, or the tree holds a symbolic link, a
            special file, or an unreadable entry.
    """
    root = Path(root)
    if not root.is_dir():
        raise DistributionError(f"tree root is not a directory: {root}")
    directories: dict[str, None] = {}
    files: dict[str, _TreeFile] = {}

    def walk(path: Path, relative: PurePosixPath) -> None:
        try:
            info = path.lstat()
        except OSError as exc:
            raise DistributionError(
                f"cannot stat {relative.as_posix()!r}: {exc}"
            ) from exc
        if stat.S_ISLNK(info.st_mode):
            raise DistributionError(
                f"tree contains a symbolic link: {relative.as_posix()!r}"
            )
        if stat.S_ISDIR(info.st_mode):
            if relative.parts:
                directories[relative.as_posix()] = None
            try:
                children = sorted(os.scandir(path), key=lambda entry: entry.name)
            except OSError as exc:
                raise DistributionError(
                    f"cannot read directory {relative.as_posix()!r}: {exc}"
                ) from exc
            for child in children:
                name = child.name
                if name == ".git" or _is_default_excluded(name):
                    continue
                if not relative.parts and name in root_excluded:
                    continue
                walk(Path(child.path), relative / name)
            return
        if not stat.S_ISREG(info.st_mode):
            raise DistributionError(
                f"tree contains a non-regular file: {relative.as_posix()!r}"
            )
        files[relative.as_posix()] = _TreeFile(
            relative_path=relative.as_posix(),
            source=path,
            mode=0o755 if info.st_mode & 0o111 else 0o644,
            size=info.st_size,
        )

    included = list(include) or [""]
    seen: set[str] = set()
    for raw in included:
        if not isinstance(raw, str) or not raw.strip():
            relative = PurePosixPath()
            if "." in seen:
                continue
            seen.add(".")
        else:
            posix = PurePosixPath(raw)
            windows = PureWindowsPath(raw)
            if (
                posix.is_absolute()
                or windows.is_absolute()
                or windows.drive
                or windows.root
            ):
                raise DistributionError(
                    f"a packaged path must be relative to the root: {raw!r}"
                )
            if ".." in posix.parts or ".." in windows.parts or "\\" in raw:
                raise DistributionError(
                    f"a packaged path must not hold '..' or backslashes: {raw!r}"
                )
            relative = posix
            if relative.as_posix() in seen:
                continue
            seen.add(relative.as_posix())
        path = root.joinpath(*relative.parts) if relative.parts else root
        if not os.path.lexists(path):
            raise DistributionError(f"packaged path does not exist: {raw!r}")
        walk(path, relative)
    return list(directories), [files[key] for key in sorted(files)]


def _step_shared_files(repo_root: Path, record: StepReleaseRecord) -> list[str]:
    """The shared file paths a step release's archive must carry.

    The shared files are read from the step's definition, the only place they
    are declared; the release record's content hash covers exactly the step
    directory plus these files.

    Raises:
        DistributionError: If the definition cannot be loaded.
    """
    from gbcommon.catalogue.steprelease import load_step_definition

    try:
        definition = load_step_definition(Path(repo_root), record.dir)
    except ValueError as exc:
        raise DistributionError(f"cannot load the step definition: {exc}") from exc
    return list(definition.shared_files)


def _step_tree_files(repo_root: Path, record: StepReleaseRecord) -> list[_TreeFile]:
    """The files a step release archive carries: the step dir and shared files.

    The shared files are read from the step's definition, the only place they
    are declared; the release record's content hash covers exactly these
    files, so the archive carries exactly what verification recomputes.

    Raises:
        DistributionError: If the definition cannot be loaded or the tree
            cannot be collected.
    """
    _directories, files = _collect_tree(
        Path(repo_root), [record.dir, *_step_shared_files(Path(repo_root), record)]
    )
    return files


def _channel_tree_files(channel_root: Path) -> tuple[list[str], list[_TreeFile]]:
    """Collect the files a channel package carries and nothing else.

    The package carries ``channel.yaml``, ``channel.yaml.sig``, the public
    keys under ``keys/`` and the root's README and LICENSE files.  A PEM
    that holds a private key is refused rather than published.

    Args:
        channel_root: The channel repository's root directory.

    Returns:
        The ``keys`` directory (when a key is carried) and the sorted files.

    Raises:
        DistributionError: If the root is not a directory, a selected entry
            is not a regular file, or a key PEM holds a private key.
    """
    root = Path(channel_root)
    if not root.is_dir():
        raise DistributionError(f"channel root is not a directory: {root}")
    directories: dict[str, None] = {}
    files: dict[str, _TreeFile] = {}

    def add(path: Path, relative: str) -> None:
        try:
            info = path.lstat()
        except OSError as exc:
            raise DistributionError(f"cannot stat {relative!r}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise DistributionError(
                f"channel tree entry {relative!r} is not a regular file"
            )
        files[relative] = _TreeFile(
            relative_path=relative,
            source=path,
            mode=0o755 if info.st_mode & 0o111 else 0o644,
            size=info.st_size,
        )

    for name in _CHANNEL_ROOT_FILES:
        path = root / name
        if os.path.lexists(path):
            add(path, name)
    keys_dir = root / "keys"
    if os.path.lexists(keys_dir):
        if keys_dir.is_symlink() or not keys_dir.is_dir():
            raise DistributionError("channel tree entry 'keys' is not a directory")
        directories["keys"] = None
        for child in sorted(keys_dir.iterdir(), key=lambda entry: entry.name):
            if child.suffix != ".pem":
                continue
            try:
                content = child.read_bytes()
            except OSError as exc:
                raise DistributionError(
                    f"cannot read channel key {child.name!r}: {exc}"
                ) from exc
            if b"PRIVATE KEY" in content:
                raise DistributionError(
                    f"channel key {child.name!r} holds a private key; only "
                    "public keys are published"
                )
            add(child, f"keys/{child.name}")
    for child in sorted(root.iterdir(), key=lambda entry: entry.name):
        if not child.is_file() or child.is_symlink():
            continue
        if any(
            fnmatch.fnmatchcase(child.name, pattern)
            for pattern in _CHANNEL_DOCUMENTATION
        ):
            add(child, child.name)
    if "keys" in directories and not any(name.startswith("keys/") for name in files):
        del directories["keys"]
    return list(directories), [files[key] for key in sorted(files)]


def _validate_member_name(name: str) -> PurePosixPath:
    """Validate an archive member name and return it as a relative path.

    Args:
        name: The member name from a zip or tar archive.

    Returns:
        The normalised relative path.

    Raises:
        DistributionError: If the name is absolute, has a ``..`` component,
            uses Windows path syntax, or is otherwise unsafe to extract.
    """
    if not isinstance(name, str) or not name or "\x00" in name:
        raise DistributionError(f"unsafe archive member {name!r}: invalid name")
    posix = PurePosixPath(name)
    windows = PureWindowsPath(name)
    if posix.is_absolute() or windows.is_absolute() or windows.drive or windows.root:
        raise DistributionError(
            f"unsafe archive member {name!r}: absolute paths are not allowed"
        )
    if ".." in posix.parts or ".." in windows.parts:
        raise DistributionError(
            f"unsafe archive member {name!r}: '..' components are not allowed"
        )
    if "\\" in name:
        raise DistributionError(
            f"unsafe archive member {name!r}: backslashes are not allowed"
        )
    parts = tuple(part for part in posix.parts if part not in ("", "."))
    if not parts:
        raise DistributionError(f"unsafe archive member {name!r}: empty path")
    return PurePosixPath(*parts)


def _refuse_excluded_member(relative: PurePosixPath, member: str) -> None:
    """Refuse an archive member whose path the content hash skips.

    The content hash skips names such as ``__pycache__`` and ``*.pyc``, so
    a tree that carries one cannot be verified.  Refusing the member keeps
    an archive from planting code the hash does not cover.

    Raises:
        DistributionError: If a path component matches a default exclude.
    """
    for part in relative.parts:
        if _is_default_excluded(part):
            raise DistributionError(
                f"unsafe archive member {member!r}: {part!r} is a name the "
                "content hash skips"
            )


def _safe_target(destination: Path, relative: PurePosixPath, member: str) -> Path:
    """Return the extraction path for ``relative``, ensuring it stays in ``destination``."""
    destination_resolved = destination.resolve(strict=False)
    target = destination.joinpath(*relative.parts)
    try:
        resolved = target.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise DistributionError(
            f"unsafe archive member {member!r}: cannot resolve destination: {exc}"
        ) from exc
    if not resolved.is_relative_to(destination_resolved):
        raise DistributionError(
            f"unsafe archive member {member!r}: extracts outside the destination"
        )
    return target


# ---------------------------------------------------------------------------
# Python package (wheel)


def _parse_record(record_json: bytes) -> StepReleaseRecord:
    """Parse a step release record, normalising failure to DistributionError."""
    try:
        return StepReleaseRecord.from_json(record_json)
    except ValueError as exc:
        raise DistributionError(f"invalid step release record: {exc}") from exc


def _normalise_package_name(package: str) -> str:
    """Return the PEP 503 normalised form of a distribution name."""
    return re.sub(r"[-_.]+", "-", package).lower()


def _wheel_distribution_name(package: str) -> str:
    """Return a wheel filename's distribution component for ``package``.

    The component is the PEP 503 normalised name with ``-`` replaced by ``_``
    (PEP 427 escaping).  Both building and fetching wheel names use this, so a
    name with runs of ``-``, ``_`` or ``.`` resolves to the same file.
    """
    return _normalise_package_name(package).replace("-", "_")


def _step_distribution_name(channel: str, step: str) -> str:
    """Return the PyPI distribution name of a step release.

    The channel index's naming rule: ``<channel>-<step path with dashes>``,
    e.g. ``acme-eval-score`` for ``eval/score`` in channel ``acme``.
    """
    return f"{channel}-{step.replace('/', '-')}"


def _step_package_directory(channel: str, step: str) -> str:
    """Return the wheel's top-level package directory name of a step release."""
    return "gb_step_" + _wheel_distribution_name(_step_distribution_name(channel, step))


def _channel_distribution_name(channel: str) -> str:
    """Return the PyPI distribution name of a channel index."""
    return f"gb-channel-{channel}"


def _channel_package_directory(channel: str) -> str:
    """Return the wheel's top-level package directory name of a channel index."""
    return _wheel_distribution_name(_channel_distribution_name(channel))


def _wheel_filename(distribution: str, version: str) -> str:
    """Return the wheel file name of a release."""
    return f"{_wheel_distribution_name(distribution)}-{version}-py3-none-any.whl"


def _step_metadata_bytes(channel: str, record: StepReleaseRecord) -> bytes:
    """Render the wheel's ``METADATA`` file of a step release."""
    return (
        "Metadata-Version: 2.1\n"
        f"Name: {_step_distribution_name(channel, record.step)}\n"
        f"Version: {record.version}\n"
        f"Summary: Granite.build step release {channel}/{record.step} "
        f"{record.version}\n"
        "\n"
    ).encode("utf-8")


def _channel_metadata_bytes(channel: str, version: str) -> bytes:
    """Render the wheel's ``METADATA`` file of a channel index."""
    return (
        "Metadata-Version: 2.1\n"
        f"Name: {_channel_distribution_name(channel)}\n"
        f"Version: {version}\n"
        f"Summary: Granite.build channel index {channel} {version}\n"
        "\n"
    ).encode("utf-8")


def _wheel_info_bytes() -> bytes:
    """Render the wheel's ``WHEEL`` file."""
    return (
        "Wheel-Version: 1.0\n"
        "Generator: gb-channel\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
        "\n"
    ).encode("utf-8")


def _record_hash(data: bytes) -> str:
    """Return a PEP 376 ``sha256=`` URL-safe base64 digest without padding."""
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
    return f"sha256={digest.rstrip(b'=').decode('ascii')}"


def _record_bytes(entries: dict[str, tuple[bytes, int]], record_path: str) -> bytes:
    """Render a wheel ``RECORD`` file.

    Args:
        entries: Archive path to ``(content, mode)`` for every file except
            ``RECORD`` itself.
        record_path: Archive path of ``RECORD``.

    Returns:
        The CSV encoded record, sorted by archive path.
    """
    rows: list[tuple[str, str, str]] = []
    for path, (data, _mode) in entries.items():
        rows.append((path, _record_hash(data), str(len(data))))
    rows.append((record_path, "", ""))
    rows.sort(key=lambda row: row[0])
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", quotechar='"', lineterminator="\n")
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def _signature_bytes(signature: str) -> bytes:
    """Encode a base64 signature as the bytes stored in an archive."""
    if not isinstance(signature, str):
        raise DistributionError("signature must be a base64 string")
    try:
        return signature.encode("ascii")
    except UnicodeEncodeError as exc:
        raise DistributionError("signature must be a base64 string") from exc


def _write_wheel(
    entries: dict[str, tuple[bytes, int]], out_dir: Path, filename: str
) -> Path:
    """Write ``entries`` as a deterministic wheel; return its path."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = out_dir / filename
    try:
        with zipfile.ZipFile(
            wheel_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
        ) as archive:
            for name in sorted(entries):
                data, mode = entries[name]
                info = zipfile.ZipInfo(name, date_time=_WHEEL_TIMESTAMP)
                info.create_system = 3
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (stat.S_IFREG | mode) << 16
                archive.writestr(info, data)
    except (OSError, zipfile.BadZipFile) as exc:
        raise DistributionError(f"cannot write wheel {wheel_path}: {exc}") from exc
    return wheel_path


def build_step_wheel(
    repo_root: Path,
    record_json: bytes,
    signature: str,
    channel: str,
    out_dir: Path,
) -> Path:
    """Build a wheel that carries a step release.

    The wheel is an archive, not an installable Python package: nothing in it
    is imported or executed.  Its entries, timestamps and modes are fixed so
    two builds of the same tree and record are byte-identical.  The tree it
    carries is the step directory plus the shared files its definition
    declares, at their repository-relative paths, so unpacking it yields a
    root :func:`gbcommon.catalogue.steprelease.verify_step_release` accepts.

    Args:
        repo_root: The step repository's root directory (the working tree the
            record's content hash was computed from).
        record_json: The exact canonical JSON bytes that were signed.
        signature: The base64 signature over ``record_json``.
        channel: The channel the release is distributed through; with the
            step's path it names the wheel (``<channel>-<step-with-dashes>``).
        out_dir: Directory to write the wheel into.

    Returns:
        The path of the wheel.

    Raises:
        DistributionError: If the record is invalid or the tree cannot be read.
    """
    record = _parse_record(record_json)
    package_dir = _step_package_directory(channel, record.step)
    dist_info = f"{package_dir}-{record.version}.dist-info"
    entries: dict[str, tuple[bytes, int]] = {}
    for item in _step_tree_files(Path(repo_root), record):
        try:
            data = item.source.read_bytes()
        except OSError as exc:
            raise DistributionError(
                f"cannot read step file {item.relative_path!r}: {exc}"
            ) from exc
        entries[f"{package_dir}/tree/{item.relative_path}"] = (data, item.mode)
    entries[f"{package_dir}/release.json"] = (bytes(record_json), 0o644)
    entries[f"{package_dir}/release.sig"] = (_signature_bytes(signature), 0o644)
    entries[f"{dist_info}/METADATA"] = (_step_metadata_bytes(channel, record), 0o644)
    entries[f"{dist_info}/WHEEL"] = (_wheel_info_bytes(), 0o644)
    record_path = f"{dist_info}/RECORD"
    entries[record_path] = (_record_bytes(entries, record_path), 0o644)
    return _write_wheel(
        entries,
        Path(out_dir),
        _wheel_filename(_step_distribution_name(channel, record.step), record.version),
    )


def build_channel_wheel(
    channel_root: Path,
    channel: str,
    version: str,
    out_dir: Path,
) -> Path:
    """Build a wheel that carries a channel index.

    The tree is a fixed list: ``channel.yaml``, its signature, the public
    keys under ``keys/`` and the root's README and LICENSE files.  Git
    metadata, the maintainer's private ``.keys/``, the server's own
    ``offered.json`` and any other file are never published, so the server
    unpacks it and verifies the index exactly as it does a git checkout.

    Args:
        channel_root: The channel repository's root directory.
        channel: The channel's name.
        version: The index's version (``MAJOR.MINOR.PATCH``), the maintainer's
            choice; on an index server it orders the published indexes.
        out_dir: Directory to write the wheel into.

    Returns:
        The path of the wheel.

    Raises:
        DistributionError: If the tree cannot be read.
    """
    if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
        raise DistributionError(
            f"the channel index version must be MAJOR.MINOR.PATCH: {version!r}"
        )
    package_dir = _channel_package_directory(channel)
    dist_info = f"{package_dir}-{version}.dist-info"
    _directories, files = _channel_tree_files(Path(channel_root))
    entries: dict[str, tuple[bytes, int]] = {}
    for item in files:
        try:
            data = item.source.read_bytes()
        except OSError as exc:
            raise DistributionError(
                f"cannot read channel file {item.relative_path!r}: {exc}"
            ) from exc
        entries[f"{package_dir}/tree/{item.relative_path}"] = (data, item.mode)
    entries[f"{dist_info}/METADATA"] = (
        _channel_metadata_bytes(channel, version),
        0o644,
    )
    entries[f"{dist_info}/WHEEL"] = (_wheel_info_bytes(), 0o644)
    record_path = f"{dist_info}/RECORD"
    entries[record_path] = (_record_bytes(entries, record_path), 0o644)
    return _write_wheel(
        entries,
        Path(out_dir),
        _wheel_filename(_channel_distribution_name(channel), version),
    )


def _unpack_wheel(wheel: Path, dest: Path) -> dict[str, Path]:
    """Extract a wheel safely; return the archive paths of regular files.

    Every member is validated before any file is written.  Absolute paths,
    ``..`` components, links and special files are rejected.

    Raises:
        DistributionError: If the wheel is malformed or a member is unsafe.
    """
    wheel = Path(wheel)
    dest = Path(dest)
    try:
        archive = zipfile.ZipFile(wheel, mode="r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise DistributionError(f"cannot open wheel {wheel}: {exc}") from exc

    with archive:
        infos = archive.infolist()
        seen: set[str] = set()
        file_members: dict[str, str] = {}
        for info in infos:
            relative = _validate_member_name(info.filename)
            _refuse_excluded_member(relative, info.filename)
            key = relative.as_posix()
            if key in seen:
                raise DistributionError(
                    f"unsafe archive member {info.filename!r}: duplicate path"
                )
            seen.add(key)
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise DistributionError(
                    f"unsafe archive member {info.filename!r}: "
                    "symbolic links are not allowed"
                )
            is_dir = info.filename.endswith("/") or stat.S_ISDIR(mode)
            file_type = stat.S_IFMT(mode)
            if not is_dir and file_type not in (0, stat.S_IFREG):
                raise DistributionError(
                    f"unsafe archive member {info.filename!r}: "
                    "special files are not allowed"
                )
            if not is_dir:
                file_members[key] = info.filename

        # A file cannot be the parent of another member: extraction would fail
        # with a raw FileExistsError when creating the child's directory.
        for info in infos:
            relative = _validate_member_name(info.filename)
            for parent in relative.parents:
                parent_key = parent.as_posix()
                if parent_key == ".":
                    break
                if parent_key in file_members:
                    raise DistributionError(
                        f"unsafe archive member {info.filename!r}: parent "
                        f"{file_members[parent_key]!r} is also a file member"
                    )

        try:
            dest.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DistributionError(f"cannot create destination {dest}: {exc}") from exc
        extracted: dict[str, Path] = {}
        for info in infos:
            relative = _validate_member_name(info.filename)
            mode = info.external_attr >> 16
            is_dir = info.filename.endswith("/") or stat.S_ISDIR(mode)
            target = _safe_target(dest, relative, info.filename)
            try:
                if is_dir:
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                data = archive.read(info)
                target.write_bytes(data)
                target.chmod(0o755 if mode & 0o111 else 0o644)
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                raise DistributionError(
                    f"cannot extract archive member {info.filename!r}: {exc}"
                ) from exc
            extracted[relative.as_posix()] = target
    return extracted


def unpack_step_wheel(wheel: Path, dest: Path) -> StepBundle:
    """Extract a step release wheel without importing or installing anything.

    Args:
        wheel: The wheel to unpack.
        dest: Directory to extract into.

    Returns:
        The extracted tree, signed record bytes and signature.

    Raises:
        DistributionError: If the wheel is malformed, a member is unsafe, or
            it does not hold exactly one step release.
    """
    extracted = _unpack_wheel(Path(wheel), Path(dest))
    releases = sorted(
        target
        for path, target in extracted.items()
        if path.startswith("gb_step_") and path.endswith("/release.json")
    )
    if len(releases) != 1:
        raise DistributionError("wheel must contain exactly one gb_step_*/release.json")
    package_dir = releases[0].parent
    tree = package_dir / "tree"
    signature_path = package_dir / "release.sig"
    if not tree.is_dir() or not signature_path.is_file():
        raise DistributionError(
            "wheel must contain a tree directory and release.sig next to "
            "release.json"
        )
    try:
        record_json = releases[0].read_bytes()
        signature = signature_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise DistributionError(f"cannot read release from wheel: {exc}") from exc
    return StepBundle(tree=tree, record_json=record_json, signature=signature)


def unpack_channel_wheel(wheel: Path, dest: Path) -> Path:
    """Extract a channel index wheel; return the channel repository tree.

    Raises:
        DistributionError: If the wheel is malformed, a member is unsafe, or
            it does not hold exactly one channel tree.
    """
    extracted = _unpack_wheel(Path(wheel), Path(dest))
    # _unpack_wheel returns regular files only; the tree directory of the
    # one gb_channel_* package is their common parent prefix.
    roots = {
        path.split("/tree/", 1)[0] + "/tree"
        for path in extracted
        if path.startswith("gb_channel_") and "/tree/" in path
    }
    if len(roots) != 1:
        raise DistributionError(
            "wheel must contain exactly one gb_channel_*/tree directory"
        )
    tree = dest / sorted(roots)[0]
    if not (tree / "channel.yaml").is_file():
        raise DistributionError("the channel tree carries no channel.yaml")
    return tree


def _wheel_metadata(wheel: Path) -> tuple[str, str]:
    """Read the ``Name`` and ``Version`` headers from a wheel's METADATA."""
    try:
        with zipfile.ZipFile(wheel, mode="r") as archive:
            names = [
                name
                for name in archive.namelist()
                if name.endswith(".dist-info/METADATA")
            ]
            if len(names) != 1:
                raise DistributionError(
                    "wheel must contain exactly one .dist-info/METADATA"
                )
            message = BytesParser().parsebytes(archive.read(names[0]))
    except DistributionError:
        raise
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise DistributionError(f"cannot read wheel metadata: {exc}") from exc
    name = message.get("Name")
    version = message.get("Version")
    if not name or not version:
        raise DistributionError("wheel METADATA must have Name and Version")
    return str(name), str(version)


def publish_wheel(
    wheel: Path,
    upload_url: str,
    username: str = "",
    password: str = "",
    *,
    access: HttpAccess | None = None,
) -> None:
    """Upload a wheel through the legacy PyPI upload API.

    Basic auth is sent with the upload request, as upload clients do.

    Args:
        wheel: The wheel to upload.
        upload_url: The index's upload endpoint.
        username: Basic-auth user name; overrides ``access.username``.
        password: Basic-auth password; used with ``username``.
        access: Credentials and host limits.

    Raises:
        DistributionError: If the URL is a public index or not allowed, the
            wheel is malformed, or the index rejects the upload.
    """
    _refuse_public_target(upload_url)
    if username:
        access = HttpAccess(
            username=username,
            password=password,
            allowed_hosts=access.allowed_hosts if access else None,
        )
    wheel = Path(wheel)
    name, version = _wheel_metadata(wheel)
    try:
        content = wheel.read_bytes()
    except OSError as exc:
        raise DistributionError(f"cannot read wheel {wheel}: {exc}") from exc
    fields = {
        ":action": "file_upload",
        "protocol_version": "1",
        "name": name,
        "version": version,
        "filetype": "bdist_wheel",
        "pyversion": "py3",
        "metadata_version": "2.1",
        "sha256_digest": hashlib.sha256(content).hexdigest(),
    }
    _request(
        "POST",
        upload_url,
        allowed=(200, 201),
        data=fields,
        files={
            "content": (
                wheel.name,
                content,
                "application/octet-stream",
            )
        },
        access=access,
        preemptive_basic=True,
    )


class _LinkParser(HTMLParser):
    """Collect the hrefs of the anchors on a PEP 503 simple page."""

    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for key, value in attrs:
            if key.lower() == "href" and value:
                self.hrefs.append(value)


def _normalise_sha256(value: str, what: str) -> str:
    """Return the lower-case hex of a ``sha256:<hex>`` or bare hex digest."""
    if not isinstance(value, str):
        raise DistributionError(f"{what} must be a sha256 hex digest")
    hex_value = value.lower()
    if hex_value.startswith("sha256:"):
        hex_value = hex_value[len("sha256:") :]
    if not re.fullmatch(r"[0-9a-f]{64}", hex_value):
        raise DistributionError(f"{what} must be a sha256 hex digest: {value!r}")
    return hex_value


def _fragment_sha256(fragment: str) -> str:
    """Return the lower-cased ``sha256=`` value of a URL fragment, or ``""``."""
    for part in fragment.split("&"):
        if part.startswith("sha256="):
            return part[len("sha256=") :].lower()
    return ""


def _simple_page_links(
    simple_url: str,
    package: str,
    access: HttpAccess | None,
) -> tuple[str, list[tuple[str, str, str]]]:
    """Fetch a project's simple page; return its URL and wheel links.

    The page is streamed and refused once it exceeds
    :data:`SIMPLE_PAGE_LIMIT`, before any of it is parsed: the index is one
    of the actors verification defends against, and an unbounded page is a
    way to exhaust the process before a hash is ever checked.

    Returns:
        ``(page_url, [(filename, absolute url, fragment sha256 hex)])`` for
        every wheel link on the page.

    Raises:
        DistributionError: If the page cannot be fetched or parsed, or is
            larger than the cap.
    """
    if not isinstance(package, str) or not package:
        raise DistributionError("a package name is required")
    access = access if access is not None else HttpAccess()
    normalised = _normalise_package_name(package)
    page_url = f"{simple_url.rstrip('/')}/{quote(normalised)}"
    if not page_url.endswith("/"):
        page_url += "/"
    response = _request("GET", page_url, access=access, max_bytes=SIMPLE_PAGE_LIMIT)
    parser = _LinkParser()
    try:
        parser.feed(response.text)
    except Exception as exc:  # HTMLParser raises a variety of exceptions
        raise DistributionError(f"cannot parse simple page {page_url}: {exc}") from exc
    links: list[tuple[str, str, str]] = []
    for href in parser.hrefs:
        url = urljoin(page_url, href)
        filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        if not filename.endswith(".whl"):
            continue
        links.append((filename, url, _fragment_sha256(urlsplit(url).fragment)))
    return page_url, links


def _download_wheel(
    page_url: str,
    download_url: str,
    dest_dir: Path,
    pinned: str,
    access: HttpAccess,
) -> Path:
    """Download one wheel link, checking its fragment and pinned sha256.

    The body is streamed and refused once it exceeds :data:`WHEEL_LIMIT`,
    before the sha256 is computed: the download happens before any
    verification, so an unbounded response is a way to exhaust the process
    (and the scratch disk) with bytes no hash ever checks.
    """
    parts = urlsplit(download_url)
    # Fragments are client-side only; do not send them on the request line.
    fetch_url = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    downloaded = _request(
        "GET",
        fetch_url,
        follow_redirects=True,
        access=access,
        credential_origin=page_url,
        max_bytes=WHEEL_LIMIT,
    )
    actual_hash = hashlib.sha256(downloaded.content).hexdigest()
    expected_hash = _fragment_sha256(parts.fragment)
    if expected_hash and actual_hash != expected_hash:
        raise DistributionError(
            f"sha256 mismatch for {download_url}: "
            f"expected {expected_hash}, got {actual_hash}"
        )
    if pinned and actual_hash != pinned:
        raise DistributionError(f"wheel sha256 is {actual_hash}, pinned {pinned}")

    filename = unquote(parts.path.rsplit("/", 1)[-1])
    if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename:
        raise DistributionError(f"unsafe wheel file name {filename!r}")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    destination = dest_dir / filename
    try:
        destination.write_bytes(downloaded.content)
    except OSError as exc:
        raise DistributionError(f"cannot write {destination}: {exc}") from exc
    return destination


def _wheel_version(filename: str, distribution: str) -> "str | None":
    """The semver version a wheel filename carries, or None if not one."""
    prefix = f"{_wheel_distribution_name(distribution)}-"
    if not filename.startswith(prefix) or not filename.endswith("-py3-none-any.whl"):
        return None
    version = filename[len(prefix) : -len("-py3-none-any.whl")]
    return version if _SEMVER_RE.fullmatch(version) else None


def fetch_wheel(
    simple_url: str,
    package: str,
    version: str,
    dest_dir: Path,
    *,
    expected_sha256: str = "",
    access: HttpAccess | None = None,
) -> Path:
    """Download a wheel for ``package`` and ``version`` from a simple index.

    Credentials in ``access`` go to the index's own service only; a wheel
    link or redirect to another host is fetched without them.

    Args:
        simple_url: Base URL of the PEP 503 simple index.
        package: The distribution name, e.g. ``acme-eval-score``.
        version: The exact version to fetch.
        dest_dir: Directory to write the downloaded wheel into.
        expected_sha256: The pinned sha256 of the wheel, ``sha256:<hex>`` or
            bare hex.  Links whose ``#sha256=`` fragment names another digest
            are skipped, and the downloaded bytes must match.
        access: Credentials and host limits.

    Returns:
        The path of the downloaded wheel.

    Raises:
        DistributionError: If the URL is not allowed, the index has no
            matching wheel, the download fails, the ``#sha256=`` fragment
            does not match the content, or the content does not match
            ``expected_sha256``.
    """
    if not isinstance(version, str) or not version:
        raise DistributionError("a package version is required")
    pinned = (
        _normalise_sha256(expected_sha256, "expected_sha256") if expected_sha256 else ""
    )
    access = access if access is not None else HttpAccess()
    page_url, links = _simple_page_links(simple_url, package, access)

    expected_filename = (
        f"{_wheel_distribution_name(package)}-{version}-py3-none-any.whl"
    )
    matches: list[str] = []
    skipped = 0
    for filename, url, fragment_hash in links:
        if filename != expected_filename:
            continue
        if pinned and fragment_hash and fragment_hash != pinned:
            skipped += 1
            continue
        matches.append(url)
    if not matches:
        if skipped:
            raise DistributionError(
                f"no wheel for {package} {version} at {page_url} has the "
                f"pinned sha256 {pinned}"
            )
        raise DistributionError(f"no wheel for {package} {version} at {page_url}")

    return _download_wheel(page_url, matches[0], Path(dest_dir), pinned, access)


def fetch_latest_wheel(
    simple_url: str,
    package: str,
    dest_dir: Path,
    *,
    access: HttpAccess | None = None,
) -> Path:
    """Download the newest wheel of ``package`` from a simple index.

    Of the project's ``py3-none-any`` wheels, the one whose version is the
    highest ``MAJOR.MINOR.PATCH`` wins (a version that is not semver is
    ignored); this is how a server finds the newest published channel index.

    Args:
        simple_url: Base URL of the PEP 503 simple index.
        package: The distribution name, e.g. ``gb-channel-acme``.
        dest_dir: Directory to write the downloaded wheel into.
        access: Credentials and host limits.

    Returns:
        The path of the downloaded wheel.

    Raises:
        DistributionError: If the URL is not allowed, the project has no
            semver wheel, or the download fails.
    """
    access = access if access is not None else HttpAccess()
    page_url, links = _simple_page_links(simple_url, package, access)
    newest: tuple[tuple[int, int, int], str, str] | None = None
    for filename, url, _fragment in links:
        version = _wheel_version(filename, package)
        if version is None:
            continue
        key = tuple(int(part) for part in version.split("."))
        if newest is None or key > newest[0]:  # type: ignore[operator]
            newest = (key, version, url)  # type: ignore[assignment]
    if newest is None:
        raise DistributionError(f"no versioned wheel for {package} at {page_url}")
    _key, version, url = newest
    return _download_wheel(page_url, url, Path(dest_dir), "", access)


# ---------------------------------------------------------------------------
# OCI artifact


def _canonical_json(value: Any) -> bytes:
    """Return compact, key-sorted JSON bytes."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(data: bytes) -> str:
    """Return ``sha256:<hex>`` for ``data``."""
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def _descriptor(media_type: str, data: bytes) -> dict[str, Any]:
    """Build an OCI content descriptor for ``data``."""
    return {
        "mediaType": media_type,
        "digest": _digest(data),
        "size": len(data),
    }


def _tree_tar_gz(directories: list[str], files: list[_TreeFile]) -> bytes:
    """Return the deterministic tar+gzip layer of a packaged tree."""
    items: list[tuple[str, bool, _TreeFile | None]] = [
        (directory, True, None) for directory in directories
    ] + [(item.relative_path, False, item) for item in files]
    items.sort(key=lambda entry: entry[0])

    raw = io.BytesIO()
    with gzip.GzipFile(
        filename="",
        mode="wb",
        fileobj=raw,
        compresslevel=9,
        mtime=0,
    ) as compressed:
        with tarfile.open(
            fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT
        ) as archive:
            for relative, is_dir, item in items:
                info = tarfile.TarInfo(relative)
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                if is_dir:
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    info.size = 0
                    archive.addfile(info)
                    continue
                assert item is not None
                info.type = tarfile.REGTYPE
                info.mode = item.mode
                info.size = item.size
                try:
                    with item.source.open("rb") as stream:
                        archive.addfile(info, stream)
                except OSError as exc:
                    raise DistributionError(
                        f"cannot read tree file {relative!r}: {exc}"
                    ) from exc
    return raw.getvalue()


def _step_config_bytes(channel: str, record: StepReleaseRecord) -> bytes:
    """Render the OCI config blob of a step release."""
    return _canonical_json(
        {
            "channel": channel,
            "step": record.step,
            "version": record.version,
            "commit": record.commit,
        }
    )


def _channel_config_bytes(channel: str, version: str) -> bytes:
    """Render the OCI config blob of a channel index."""
    return _canonical_json({"channel": channel, "version": version})


def _write_blob(blobs_dir: Path, data: bytes) -> str:
    """Write a blob below ``blobs/sha256`` and return its digest."""
    digest = _digest(data)
    path = blobs_dir / digest.split(":", 1)[1]
    try:
        path.write_bytes(data)
    except OSError as exc:
        raise DistributionError(f"cannot write blob {digest}: {exc}") from exc
    return digest


def _write_oci_layout(
    config: bytes,
    config_media_type: str,
    layers: list[tuple[str, bytes]],
    artifact_type: str,
    out_dir: Path,
) -> Path:
    """Write an OCI image layout; return its directory."""
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "artifactType": artifact_type,
        "config": _descriptor(config_media_type, config),
        "layers": [_descriptor(media_type, data) for media_type, data in layers],
    }
    manifest_bytes = _canonical_json(manifest)

    layout = Path(out_dir)
    blobs_dir = layout / "blobs" / "sha256"
    try:
        blobs_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DistributionError(f"cannot create OCI layout {layout}: {exc}") from exc
    _write_blob(blobs_dir, config)
    for _media_type, data in layers:
        _write_blob(blobs_dir, data)
    manifest_digest = _write_blob(blobs_dir, manifest_bytes)

    index = {
        "schemaVersion": 2,
        "mediaType": INDEX_MEDIA_TYPE,
        "manifests": [
            {
                "mediaType": MANIFEST_MEDIA_TYPE,
                "digest": manifest_digest,
                "size": len(manifest_bytes),
            }
        ],
    }
    try:
        (layout / "oci-layout").write_bytes(
            _canonical_json({"imageLayoutVersion": "1.0.0"})
        )
        (layout / "index.json").write_bytes(_canonical_json(index))
    except OSError as exc:
        raise DistributionError(f"cannot write OCI layout {layout}: {exc}") from exc
    return layout


def build_step_oci_layout(
    repo_root: Path,
    record_json: bytes,
    signature: str,
    channel: str,
    out_dir: Path,
) -> Path:
    """Write an OCI image layout holding a step release.

    The manifest has a config blob describing the release and three layers:
    the deterministic tree tar+gzip (the step directory and its shared files,
    at their repository-relative paths), the signed record bytes, and the
    base64 signature.

    Args:
        repo_root: The step repository's root directory.
        record_json: The exact canonical JSON bytes that were signed.
        signature: The base64 signature over ``record_json``.
        channel: The channel the release is distributed through.
        out_dir: Directory to write the OCI layout into.

    Returns:
        ``out_dir``.

    Raises:
        DistributionError: If the record is invalid or the tree cannot be read.
    """
    record = _parse_record(record_json)
    directories, files = _collect_tree(
        Path(repo_root), [record.dir, *_step_shared_files(Path(repo_root), record)]
    )
    return _write_oci_layout(
        _step_config_bytes(channel, record),
        STEP_CONFIG_MEDIA_TYPE,
        [
            (STEP_TREE_MEDIA_TYPE, _tree_tar_gz(directories, files)),
            (STEP_RECORD_MEDIA_TYPE, bytes(record_json)),
            (STEP_SIGNATURE_MEDIA_TYPE, _signature_bytes(signature)),
        ],
        STEP_ARTIFACT_TYPE,
        Path(out_dir),
    )


def build_channel_oci_layout(
    channel_root: Path,
    channel: str,
    version: str,
    out_dir: Path,
) -> Path:
    """Write an OCI image layout holding a channel index.

    The manifest has a config blob naming the channel and version and one
    layer: the fixed channel tree (``channel.yaml``, its signature, the
    public keys under ``keys/`` and the root's README and LICENSE files),
    whose ``channel.yaml.sig`` the server verifies as usual.

    Args:
        channel_root: The channel repository's root directory.
        channel: The channel's name.
        version: The index's ``MAJOR.MINOR.PATCH`` version.
        out_dir: Directory to write the OCI layout into.

    Returns:
        ``out_dir``.

    Raises:
        DistributionError: If the version is malformed or the tree cannot be
            read.
    """
    if not isinstance(version, str) or not _SEMVER_RE.fullmatch(version):
        raise DistributionError(
            f"the channel index version must be MAJOR.MINOR.PATCH: {version!r}"
        )
    directories, files = _channel_tree_files(Path(channel_root))
    return _write_oci_layout(
        _channel_config_bytes(channel, version),
        CHANNEL_CONFIG_MEDIA_TYPE,
        [(CHANNEL_TREE_MEDIA_TYPE, _tree_tar_gz(directories, files))],
        CHANNEL_ARTIFACT_TYPE,
        Path(out_dir),
    )


def _read_layout_manifest(layout: Path) -> tuple[bytes, dict[str, Any]]:
    """Read and validate the manifest named by a layout's index.json."""
    layout = Path(layout)
    try:
        index = json.loads((layout / "index.json").read_bytes())
    except (OSError, ValueError) as exc:
        raise DistributionError(f"cannot read OCI index {layout}: {exc}") from exc
    manifests = index.get("manifests") if isinstance(index, dict) else None
    if not isinstance(manifests, list) or not manifests:
        raise DistributionError(f"OCI index {layout} has no manifests")
    descriptor = manifests[0]
    _check_descriptor(descriptor, "index manifest")
    manifest_bytes = _read_blob(layout, descriptor["digest"])
    if len(manifest_bytes) != descriptor["size"]:
        raise DistributionError("OCI index manifest size does not match its blob")
    try:
        manifest = json.loads(manifest_bytes)
    except ValueError as exc:
        raise DistributionError(f"OCI manifest is not valid JSON: {exc}") from exc
    return manifest_bytes, manifest


def _check_descriptor(value: Any, where: str) -> dict[str, Any]:
    """Validate an OCI content descriptor."""
    if not isinstance(value, dict):
        raise DistributionError(f"{where}: expected a descriptor object")
    digest = value.get("digest")
    size = value.get("size")
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise DistributionError(f"{where}: invalid sha256 digest {digest!r}")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise DistributionError(f"{where}: invalid size {size!r}")
    media_type = value.get("mediaType")
    if media_type is not None and not isinstance(media_type, str):
        raise DistributionError(f"{where}: invalid mediaType")
    return value


def _manifest_descriptors(manifest: Any) -> list[dict[str, Any]]:
    """Validate an image manifest and return config plus layer descriptors."""
    if not isinstance(manifest, dict):
        raise DistributionError("OCI manifest: expected a JSON object")
    if manifest.get("schemaVersion") != 2:
        raise DistributionError("OCI manifest: schemaVersion must be 2")
    media_type = manifest.get("mediaType")
    if media_type is not None and media_type != MANIFEST_MEDIA_TYPE:
        raise DistributionError(f"OCI manifest: unsupported mediaType {media_type!r}")
    config = _check_descriptor(manifest.get("config"), "OCI manifest config")
    layers = manifest.get("layers")
    if not isinstance(layers, list):
        raise DistributionError("OCI manifest: layers must be a list")
    descriptors = [config]
    for index, layer in enumerate(layers):
        descriptors.append(_check_descriptor(layer, f"OCI manifest layers[{index}]"))
    return descriptors


def _read_blob(layout: Path, digest: str) -> bytes:
    """Read a blob from a layout and verify its digest."""
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise DistributionError(f"invalid sha256 digest {digest!r}")
    path = Path(layout) / "blobs" / "sha256" / digest.split(":", 1)[1]
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise DistributionError(f"cannot read blob {digest}: {exc}") from exc
    if _digest(data) != digest:
        raise DistributionError(f"blob {digest} does not match its digest")
    return data


def _blob_url(base: str, repository: str, digest: str) -> str:
    """Return the URL of a blob."""
    return f"{base}/v2/{repository}/blobs/{digest}"


def _manifest_url(base: str, repository: str, reference: str) -> str:
    """Return the URL of a manifest."""
    return f"{base}/v2/{repository}/manifests/{reference}"


def _pull_scope(repository: str) -> str:
    """Return the OCI token scope for reading ``repository``."""
    return f"repository:{repository}:pull"


def _push_scope(repository: str) -> str:
    """Return the OCI token scope for writing ``repository``."""
    return f"repository:{repository}:pull,push"


def _fetch_blob(
    base: str,
    repository: str,
    descriptor: dict[str, Any],
    *,
    access: HttpAccess | None = None,
    scope: str = "",
) -> bytes:
    """Download a blob and verify its size and digest.

    The body is streamed and the download stops once it exceeds the lesser
    of the descriptor's size and :data:`BLOB_LIMIT`: the registry writes
    the descriptor, so its declared size alone cannot bound the buffer —
    a registry that declares a huge layer and streams data must be refused
    by the absolute cap, not accommodated until the process dies.
    """
    digest = descriptor["digest"]
    response = _request(
        "GET",
        _blob_url(base, repository, digest),
        follow_redirects=True,
        access=access,
        scope=scope or _pull_scope(repository),
        max_bytes=min(descriptor["size"], BLOB_LIMIT),
    )
    data = response.content
    if len(data) != descriptor["size"]:
        raise DistributionError(
            f"blob {digest}: size mismatch: expected {descriptor['size']}, "
            f"got {len(data)}"
        )
    if _digest(data) != digest:
        raise DistributionError(f"blob {digest}: content does not match its digest")
    return data


def _ensure_blob(
    base: str,
    repository: str,
    digest: str,
    data: bytes,
    *,
    access: HttpAccess | None = None,
) -> None:
    """Upload a blob unless the registry already has it."""
    if _digest(data) != digest:
        raise DistributionError(f"local blob does not match digest {digest}")
    scope = _push_scope(repository)
    head = _request(
        "HEAD",
        _blob_url(base, repository, digest),
        allowed=(200, 404),
        access=access,
        scope=scope,
    )
    if head.status_code == 200:
        return
    post = _request(
        "POST",
        f"{base}/v2/{repository}/blobs/uploads/",
        allowed=(201, 202),
        access=access,
        scope=scope,
    )
    location = post.headers.get("Location")
    if post.status_code == 201 and not location:
        # A 201 without an upload location claims the blob was stored, but the
        # POST carried no content.  Confirm it before believing it.
        head = _request(
            "HEAD",
            _blob_url(base, repository, digest),
            allowed=(200, 404),
            access=access,
            scope=scope,
        )
        if head.status_code != 200:
            raise DistributionError(
                f"registry reported blob {digest} uploaded but it is not available"
            )
        return
    if not location:
        raise DistributionError(
            f"registry did not return an upload location for {digest}"
        )
    _request(
        "PUT",
        _upload_url(base, location, digest),
        allowed=(200, 201, 204),
        data=data,
        headers={"Content-Type": "application/octet-stream"},
        access=access,
        scope=scope,
        credential_origin=base,
    )


def _get_manifest(
    base: str,
    repository: str,
    reference: str,
    *,
    access: HttpAccess | None = None,
    scope: str = "",
    max_bytes: int = MANIFEST_LIMIT,
) -> tuple[bytes, dict[str, Any], str]:
    """Fetch a manifest and verify it when ``reference`` is a digest.

    The body is streamed and the request fails once it exceeds
    ``max_bytes``.
    """
    reference_path = _reference_path(reference)
    response = _request(
        "GET",
        _manifest_url(base, repository, reference_path),
        headers={"Accept": MANIFEST_MEDIA_TYPE},
        access=access,
        scope=scope or _pull_scope(repository),
        max_bytes=max_bytes,
    )
    data = response.content
    if _DIGEST_RE.fullmatch(reference) and _digest(data) != reference:
        raise DistributionError(
            f"manifest {reference}: content does not match its digest"
        )
    try:
        manifest = json.loads(data)
    except ValueError as exc:
        raise DistributionError(f"OCI manifest is not valid JSON: {exc}") from exc
    _manifest_descriptors(manifest)
    media_type = manifest.get("mediaType") or MANIFEST_MEDIA_TYPE
    return data, manifest, media_type


def _put_manifest_reference(
    base: str,
    repository: str,
    reference: str,
    manifest_bytes: bytes,
    media_type: str,
    *,
    access: HttpAccess | None = None,
) -> requests.Response:
    """Put manifest bytes under a tag or digest and return the response."""
    return _request(
        "PUT",
        _manifest_url(base, repository, _reference_path(reference)),
        allowed=(200, 201, 204),
        data=manifest_bytes,
        headers={"Content-Type": media_type},
        access=access,
        scope=_push_scope(repository),
    )


def _put_manifest(
    base: str,
    repository: str,
    tag: str,
    manifest_bytes: bytes,
    media_type: str,
    *,
    access: HttpAccess | None = None,
) -> str:
    """Put manifest bytes under ``tag`` and return the manifest digest."""
    _put_manifest_reference(
        base, repository, _tag_path(tag), manifest_bytes, media_type, access=access
    )
    return _digest(manifest_bytes)


def push_oci(
    layout: Path,
    registry: str,
    repository: str,
    tag: str,
    *,
    access: HttpAccess | None = None,
) -> str:
    """Push an OCI layout to a registry using the distribution API.

    Args:
        layout: The OCI image layout directory.
        registry: Registry base URL.
        repository: Repository path, e.g. ``acme/eval-score``.
        tag: Tag to create or update.
        access: Credentials and host limits.

    Returns:
        The manifest digest, ``sha256:<hex>``.

    Raises:
        DistributionError: If the layout is invalid, the registry is public
            or not allowed, or the registry rejects an upload.
    """
    _refuse_public_target(registry)
    access = access if access is not None else HttpAccess()
    base = _registry_base(registry)
    repository_path = _repository_path(repository)
    manifest_bytes, manifest = _read_layout_manifest(Path(layout))
    descriptors = _manifest_descriptors(manifest)
    for descriptor in descriptors:
        data = _read_blob(Path(layout), descriptor["digest"])
        if len(data) != descriptor["size"]:
            raise DistributionError(
                f"blob {descriptor['digest']}: size does not match the manifest"
            )
        _ensure_blob(base, repository_path, descriptor["digest"], data, access=access)
    media_type = manifest.get("mediaType") or MANIFEST_MEDIA_TYPE
    return _put_manifest(
        base, repository_path, tag, manifest_bytes, media_type, access=access
    )


def _extract_tree_tar(data: bytes, dest: Path) -> None:
    """Validate and extract a tree tar+gzip layer.

    All members are validated before the first byte is written.  Only
    directories and regular files are accepted.

    Args:
        data: The gzip-compressed tar layer.
        dest: Directory to extract the tree into.

    Raises:
        DistributionError: If the layer is malformed or a member is unsafe.
    """
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = archive.getmembers()
            seen: set[str] = set()
            validated: list[tuple[tarfile.TarInfo, PurePosixPath]] = []
            for member in members:
                relative = _validate_member_name(member.name)
                _refuse_excluded_member(relative, member.name)
                key = relative.as_posix()
                if key in seen:
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: duplicate path"
                    )
                seen.add(key)
                if member.issym():
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: "
                        "symbolic links are not allowed"
                    )
                if member.islnk():
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: "
                        "hard links are not allowed"
                    )
                if member.isdev():
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: "
                        "device files are not allowed"
                    )
                if not member.isdir() and not member.isreg():
                    raise DistributionError(
                        f"unsafe archive member {member.name!r}: "
                        "special files are not allowed"
                    )
                validated.append((member, relative))

            dest.mkdir(parents=True, exist_ok=True)
            for member, relative in validated:
                target = _safe_target(dest, relative, member.name)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise DistributionError(
                        f"cannot read archive member {member.name!r}"
                    )
                try:
                    with source, target.open("wb") as output:
                        shutil.copyfileobj(source, output)
                    target.chmod(0o755 if member.mode & 0o111 else 0o644)
                except OSError as exc:
                    raise DistributionError(
                        f"cannot extract archive member {member.name!r}: {exc}"
                    ) from exc
    except DistributionError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise DistributionError(f"cannot unpack tree layer: {exc}") from exc


def _pull_artifact(
    registry: str,
    repository: str,
    reference: str,
    dest: Path,
    expected_layers: list[str],
    *,
    access: HttpAccess | None = None,
) -> tuple[dict[str, Any], list[bytes], str]:
    """Pull an artifact whose layers match ``expected_layers``.

    Every blob's size and sha256 are checked against its manifest descriptor
    before anything is extracted.  Returns the manifest, the layer bytes in
    order, and the manifest digest.
    """
    access = access if access is not None else HttpAccess()
    base = _registry_base(registry)
    repository_path = _repository_path(repository)
    manifest_bytes, manifest, _media_type = _get_manifest(
        base, repository_path, reference, access=access
    )
    descriptors = _manifest_descriptors(manifest)
    layers = manifest["layers"]
    if len(layers) != len(expected_layers):
        raise DistributionError(
            f"artifact must have {len(expected_layers)} layers "
            f"({', '.join(expected_layers)}), found {len(layers)}"
        )
    for index, (descriptor, media_type) in enumerate(zip(layers, expected_layers)):
        if descriptor.get("mediaType") != media_type:
            raise DistributionError(
                f"artifact layer {index}: expected {media_type!r}, "
                f"found {descriptor.get('mediaType')!r}"
            )
    # The config is part of the artifact's identity; verify it even though
    # the record carries the same information.
    _fetch_blob(base, repository_path, descriptors[0], access=access)
    data = [
        _fetch_blob(base, repository_path, descriptor, access=access)
        for descriptor in descriptors[1:]
    ]
    return manifest, data, _digest(manifest_bytes)


def pull_step_oci(
    registry: str,
    repository: str,
    reference: str,
    dest: Path,
    *,
    access: HttpAccess | None = None,
) -> StepBundle:
    """Pull a step release artifact and unpack it.

    Args:
        registry: Registry base URL.
        repository: Repository path, e.g. ``acme/eval-score``.
        reference: Tag (the step's version) or ``sha256:<hex>`` manifest digest.
        dest: Directory to extract into; the tree goes in ``dest/tree``.
        access: Credentials and host limits.

    Returns:
        The extracted tree, signed record bytes and signature.

    Raises:
        DistributionError: If the URL is not allowed, a blob does not match
            its descriptor, or the artifact is not a step release.
    """
    _manifest, data, _digest_value = _pull_artifact(
        registry,
        repository,
        reference,
        Path(dest),
        [STEP_TREE_MEDIA_TYPE, STEP_RECORD_MEDIA_TYPE, STEP_SIGNATURE_MEDIA_TYPE],
        access=access,
    )
    tree_data, record_json, signature_data = data
    try:
        signature = signature_data.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise DistributionError(f"signature layer is not UTF-8 text: {exc}") from exc
    tree = Path(dest) / "tree"
    _extract_tree_tar(tree_data, tree)
    return StepBundle(tree=tree, record_json=record_json, signature=signature)


def pull_channel_oci(
    registry: str,
    repository: str,
    reference: str,
    dest: Path,
    *,
    access: HttpAccess | None = None,
) -> tuple[Path, str]:
    """Pull a channel index artifact and unpack it.

    Args:
        registry: Registry base URL.
        repository: Repository path, e.g. ``acme/channel``.
        reference: Tag (usually :data:`CHANNEL_INDEX_TAG`) or manifest digest.
        dest: Directory to extract into; the tree goes in ``dest/tree``.
        access: Credentials and host limits.

    Returns:
        The extracted channel repository tree and the manifest digest.

    Raises:
        DistributionError: If the URL is not allowed, a blob does not match
            its descriptor, or the artifact is not a channel index.
    """
    _manifest, data, digest = _pull_artifact(
        registry,
        repository,
        reference,
        Path(dest),
        [CHANNEL_TREE_MEDIA_TYPE],
        access=access,
    )
    tree = Path(dest) / "tree"
    _extract_tree_tar(data[0], tree)
    if not (tree / "channel.yaml").is_file():
        raise DistributionError("the channel artifact carries no channel.yaml")
    return tree, digest
