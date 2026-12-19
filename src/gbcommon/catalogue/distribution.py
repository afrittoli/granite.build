#!/usr/bin/env python3

# SPDX-License-Identifier: Apache-2.0

"""Python-package and OCI-artifact channels for catalogue releases.

A release is a catalogue tree plus the canonical JSON of its signed release
record and the base64 signature over those bytes.  Servers that cannot reach
git obtain the same three things from a Python package index or an OCI
registry and then verify them with :func:`gbcommon.catalogue.signing.verify_release`
and :func:`gbcommon.catalogue.release.verify_tree`.

Both channels are transport only.  Building an archive never executes code,
and unpacking one only extracts regular files: absolute paths, ``..``
components, symbolic links, hard links and device nodes are rejected before
anything is written.  No function has a default index or registry, and plain
HTTP is only accepted for ``localhost`` and ``127.0.0.1``.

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
from gbcommon.catalogue.release import ReleaseRecord

HTTP_TIMEOUT = 30
_MAX_REDIRECTS = 3

MANIFEST_MEDIA_TYPE = "application/vnd.oci.image.manifest.v1+json"
ARTIFACT_TYPE = "application/vnd.granite-build.catalogue.v1"
CONFIG_MEDIA_TYPE = "application/vnd.granite-build.catalogue.config.v1+json"
TREE_MEDIA_TYPE = "application/vnd.granite-build.catalogue.tree.v1.tar+gzip"
RECORD_MEDIA_TYPE = "application/vnd.granite-build.catalogue.release.v1+json"
SIGNATURE_MEDIA_TYPE = "application/vnd.granite-build.catalogue.signature.v1"
APPROVAL_MEDIA_TYPE = "application/vnd.granite-build.catalogue.approval.v1+json"
INDEX_MEDIA_TYPE = "application/vnd.oci.image.index.v1+json"
EMPTY_MEDIA_TYPE = "application/vnd.oci.empty.v1+json"
_EMPTY_CONFIG = b"{}"
REFERRER_LAYER_LIMIT = 1024 * 1024
# Upper bounds for bodies read whole: manifests (the OCI distribution spec
# asks registries to accept at least 4 MiB), referrer indexes and tokens.
MANIFEST_LIMIT = 4 * 1024 * 1024
REFERRER_INDEX_LIMIT = 1024 * 1024
_TOKEN_LIMIT = 64 * 1024
_READ_CHUNK = 64 * 1024
MAX_REFERRERS = 16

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
_WHEEL_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_ROOT_EXCLUDED_NAMES = frozenset({".git", "releases"})


class DistributionError(ValueError):
    """Raised when a release cannot be packaged, published, fetched or unpacked."""


@dataclass(frozen=True)
class ReleaseBundle:
    """The three parts of a release, as transported by either channel.

    Attributes:
        tree: Directory holding the catalogue tree.
        record_json: The exact bytes that were signed.
        signature: The base64 encoded signature over ``record_json``.
    """

    tree: Path
    record_json: bytes
    signature: str


@dataclass(frozen=True)
class _TreeFile:
    """A regular file in a catalogue tree."""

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


def _validate_url(url: str) -> str:
    """Return ``url`` if it is HTTPS or plain HTTP on the local host.

    Args:
        url: The URL to check.

    Returns:
        The URL unchanged.

    Raises:
        DistributionError: If the URL holds a backslash, whitespace or a
            control character, carries user information, has no host, uses a scheme other than
            HTTP(S), or uses plain HTTP for a non-local host.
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
    if scheme == "https" and host:
        return url
    if scheme == "http" and host in _LOCAL_HTTP_HOSTS:
        return url
    raise DistributionError(
        f"refusing URL {url!r}: plain HTTP is only allowed for localhost "
        "and 127.0.0.1"
    )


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
) -> tuple[requests.Response, str]:
    """Send one request, following redirects when asked.

    ``authorization`` is sent only while the URL belongs to the same service
    as ``origin``.  With ``max_bytes``, the final body is streamed and the
    request fails as soon as it exceeds that many bytes.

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
                _validate_url(url)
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
) -> str:
    """Fetch a registry token from a ``Bearer`` challenge's realm.

    Raises:
        DistributionError: If the realm is not an allowed URL, the token
            service refuses the request, or the response holds no token.
    """
    try:
        _validate_url(realm)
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
) -> str:
    """Return a new ``Authorization`` value for a 401, or ``""`` to give up.

    Each challenge scheme is answered at most once per request.
    """
    scheme, params = _parse_challenge(response.headers.get("WWW-Authenticate", ""))
    if scheme == "bearer" and "bearer" not in answered and params.get("realm"):
        answered.add("bearer")
        token_scope = scope or params.get("scope", "")
        token = _fetch_token(
            params["realm"], params.get("service", ""), token_scope, access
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
    _validate_url(url)
    access = access if access is not None else HttpAccess()
    _check_host(access, url, "host")
    origin = credential_origin or url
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
        )
        if response.status_code == 401 and _same_service(origin, final_url):
            authorization = _answer_challenge(response, access, origin, scope, answered)
            if authorization:
                continue
        break
    if response.status_code not in allowed:
        detail = response.text[:500] if response.content else ""
        raise DistributionError(
            f"{method} {final_url}: HTTP {response.status_code}: {detail}"
        )
    return response


def _registry_base(registry: str) -> str:
    """Validate a registry base URL and strip an optional ``/v2`` suffix."""
    if not isinstance(registry, str) or not registry.strip():
        raise DistributionError("a registry URL is required")
    url = _validate_url(registry.strip()).rstrip("/")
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
    _validate_url(url)
    if not _same_service(base, url):
        raise DistributionError(
            f"registry upload location {url!r} does not belong to {base!r}"
        )
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["digest"] = digest
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


# ---------------------------------------------------------------------------
# Catalogue tree


def _is_default_excluded(name: str) -> bool:
    """Return whether a path component matches a default exclude pattern."""
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in DEFAULT_EXCLUDES)


def _tree_entries(root: Path) -> tuple[list[str], list[_TreeFile]]:
    """Collect the directories and regular files of a catalogue tree.

    ``.git`` is skipped at any depth.  ``releases`` is skipped at the
    catalogue root, which is where ``gb catalogue release`` writes records.
    :data:`contenthash.DEFAULT_EXCLUDES` patterns apply at any depth.  Links
    and special files are rejected: an archive that contains them could not
    be unpacked by this module.

    Args:
        root: The catalogue root directory.

    Returns:
        Sorted directory paths and sorted regular-file entries.

    Raises:
        DistributionError: If the root is not a directory or the tree holds a
            symbolic link, a special file, or an unreadable entry.
    """
    root = Path(root)
    if not root.is_dir():
        raise DistributionError(f"catalogue root is not a directory: {root}")
    directories: set[str] = set()
    files: list[_TreeFile] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            if name == ".git" or _is_default_excluded(name):
                continue
            if current == root and name in _ROOT_EXCLUDED_NAMES:
                continue
            path = current / name
            relative = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
            except OSError as exc:
                raise DistributionError(f"cannot stat {relative!r}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                raise DistributionError(
                    f"catalogue tree contains a symbolic link: {relative!r}"
                )
            if not stat.S_ISDIR(info.st_mode):
                raise DistributionError(
                    f"catalogue tree contains a non-regular file: {relative!r}"
                )
            directories.add(relative)
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            if name == ".git" or _is_default_excluded(name):
                continue
            if current == root and name in _ROOT_EXCLUDED_NAMES:
                continue
            path = current / name
            relative = path.relative_to(root).as_posix()
            try:
                info = path.lstat()
            except OSError as exc:
                raise DistributionError(f"cannot stat {relative!r}: {exc}") from exc
            if stat.S_ISLNK(info.st_mode):
                raise DistributionError(
                    f"catalogue tree contains a symbolic link: {relative!r}"
                )
            if not stat.S_ISREG(info.st_mode):
                raise DistributionError(
                    f"catalogue tree contains a non-regular file: {relative!r}"
                )
            mode = 0o755 if info.st_mode & 0o111 else 0o644
            files.append(
                _TreeFile(
                    relative_path=relative,
                    source=path,
                    mode=mode,
                    size=info.st_size,
                )
            )
    files.sort(key=lambda item: item.relative_path)
    return sorted(directories), files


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


def _parse_record(record_json: bytes) -> ReleaseRecord:
    """Parse a release record, normalising failure to DistributionError."""
    try:
        return ReleaseRecord.from_json(record_json)
    except ValueError as exc:
        raise DistributionError(f"invalid release record: {exc}") from exc


def _package_directory(record: ReleaseRecord) -> str:
    """Return the wheel's top-level package directory name."""
    return f"gb_catalogue_{record.catalogue.replace('-', '_')}"


def _distribution_name(record: ReleaseRecord) -> str:
    """Return the distribution name used in wheel metadata."""
    return f"gb-catalogue-{record.catalogue}"


def _wheel_filename(record: ReleaseRecord) -> str:
    """Return the wheel file name for a release."""
    distribution = _wheel_distribution_name(_distribution_name(record))
    return f"{distribution}-{record.version}-py3-none-any.whl"


def _metadata_bytes(record: ReleaseRecord) -> bytes:
    """Render the wheel's ``METADATA`` file."""
    return (
        "Metadata-Version: 2.1\n"
        f"Name: {_distribution_name(record)}\n"
        f"Version: {record.version}\n"
        f"Summary: Granite.build catalogue release "
        f"{record.catalogue} {record.version}\n"
        "\n"
    ).encode("utf-8")


def _wheel_info_bytes() -> bytes:
    """Render the wheel's ``WHEEL`` file."""
    return (
        "Wheel-Version: 1.0\n"
        "Generator: gb-catalogue\n"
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


def build_wheel(
    root: Path,
    record_json: bytes,
    signature: str,
    out_dir: Path,
) -> Path:
    """Build a wheel that carries a catalogue tree and its release record.

    The wheel is an archive, not an installable Python package: nothing in it
    is imported or executed.  Its entries, timestamps and modes are fixed so
    two builds of the same tree and record are byte-identical.

    Args:
        root: The catalogue root directory.
        record_json: The exact canonical JSON bytes that were signed.
        signature: The base64 signature over ``record_json``.
        out_dir: Directory to write the wheel into.

    Returns:
        The path of the wheel.

    Raises:
        DistributionError: If the record is invalid or the tree cannot be read.
    """
    record = _parse_record(record_json)
    _, tree_files = _tree_entries(Path(root))
    package_dir = _package_directory(record)
    dist_info = f"{package_dir}-{record.version}.dist-info"

    entries: dict[str, tuple[bytes, int]] = {}
    for item in tree_files:
        try:
            data = item.source.read_bytes()
        except OSError as exc:
            raise DistributionError(
                f"cannot read catalogue file {item.relative_path!r}: {exc}"
            ) from exc
        entries[f"{package_dir}/tree/{item.relative_path}"] = (data, item.mode)
    entries[f"{package_dir}/release.json"] = (bytes(record_json), 0o644)
    entries[f"{package_dir}/release.sig"] = (_signature_bytes(signature), 0o644)
    entries[f"{dist_info}/METADATA"] = (_metadata_bytes(record), 0o644)
    entries[f"{dist_info}/WHEEL"] = (_wheel_info_bytes(), 0o644)
    record_path = f"{dist_info}/RECORD"
    entries[record_path] = (_record_bytes(entries, record_path), 0o644)

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = out_dir / _wheel_filename(record)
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


def unpack_wheel(wheel: Path, dest: Path) -> ReleaseBundle:
    """Extract a release wheel without importing or installing anything.

    Every member is validated before any file is written.  Absolute paths,
    ``..`` components, links and special files are rejected.

    Args:
        wheel: The wheel to unpack.
        dest: Directory to extract into.

    Returns:
        The extracted tree, signed record bytes and signature.

    Raises:
        DistributionError: If the wheel is malformed, a member is unsafe, or
            the wheel does not contain exactly one release.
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

    release_files = sorted(dest.glob("gb_catalogue_*/release.json"))
    if len(release_files) != 1:
        raise DistributionError(
            "wheel must contain exactly one gb_catalogue_*/release.json"
        )
    package_dir = release_files[0].parent
    tree = package_dir / "tree"
    signature_path = package_dir / "release.sig"
    if not tree.is_dir() or not signature_path.is_file():
        raise DistributionError(
            "wheel must contain a tree directory and release.sig next to "
            "release.json"
        )
    try:
        record_json = release_files[0].read_bytes()
        signature = signature_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise DistributionError(f"cannot read release from wheel: {exc}") from exc
    return ReleaseBundle(tree=tree, record_json=record_json, signature=signature)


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
        package: The distribution name, e.g. ``gb-catalogue-acme-eval``.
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
    if not isinstance(package, str) or not package:
        raise DistributionError("a package name is required")
    if not isinstance(version, str) or not version:
        raise DistributionError("a package version is required")
    pinned = (
        _normalise_sha256(expected_sha256, "expected_sha256") if expected_sha256 else ""
    )
    access = access if access is not None else HttpAccess()
    normalised = _normalise_package_name(package)
    page_url = f"{simple_url.rstrip('/')}/{quote(normalised)}"
    if not page_url.endswith("/"):
        page_url += "/"
    response = _request("GET", page_url, access=access)
    parser = _LinkParser()
    try:
        parser.feed(response.text)
    except Exception as exc:  # HTMLParser raises a variety of exceptions
        raise DistributionError(f"cannot parse simple page {page_url}: {exc}") from exc

    expected_filename = (
        f"{_wheel_distribution_name(package)}-{version}-py3-none-any.whl"
    )
    matches: list[str] = []
    skipped = 0
    for href in parser.hrefs:
        url = urljoin(page_url, href)
        filename = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
        if filename != expected_filename:
            continue
        fragment_hash = _fragment_sha256(urlsplit(url).fragment)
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

    download_url = matches[0]
    parts = urlsplit(download_url)
    # Fragments are client-side only; do not send them on the request line.
    fetch_url = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
    downloaded = _request(
        "GET",
        fetch_url,
        follow_redirects=True,
        access=access,
        credential_origin=page_url,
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


def _tree_tar_gz(root: Path) -> bytes:
    """Return the deterministic tar+gzip layer for a catalogue tree."""
    directories, files = _tree_entries(Path(root))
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
                        f"cannot read catalogue file {relative!r}: {exc}"
                    ) from exc
    return raw.getvalue()


def _config_bytes(record: ReleaseRecord) -> bytes:
    """Render the OCI config blob for a release."""
    return _canonical_json(
        {
            "catalogue": record.catalogue,
            "version": record.version,
            "commit": record.commit,
        }
    )


def _write_blob(blobs_dir: Path, data: bytes) -> str:
    """Write a blob below ``blobs/sha256`` and return its digest."""
    digest = _digest(data)
    path = blobs_dir / digest.split(":", 1)[1]
    try:
        path.write_bytes(data)
    except OSError as exc:
        raise DistributionError(f"cannot write blob {digest}: {exc}") from exc
    return digest


def build_oci_layout(
    root: Path,
    record_json: bytes,
    signature: str,
    out_dir: Path,
    *,
    tree_only: bool = False,
) -> Path:
    """Write an OCI image layout holding a catalogue release.

    The manifest has an empty-ish config blob describing the release and three
    layers: the deterministic tree tar+gzip, the signed record bytes, and the
    base64 signature.  A tree-only artifact has the tree layer alone; its
    record and signature are published as a release referrer
    (:func:`push_referrer` with :data:`RECORD_MEDIA_TYPE`).

    Args:
        root: The catalogue root directory.
        record_json: The exact canonical JSON bytes that were signed.  A
            tree-only artifact uses it only for the config blob.
        signature: The base64 signature over ``record_json``; ignored for a
            tree-only artifact.
        out_dir: Directory to write the OCI layout into.
        tree_only: Write the tree layer only.

    Returns:
        ``out_dir``.

    Raises:
        DistributionError: If the record is invalid or the tree cannot be read.
    """
    record = _parse_record(record_json)
    config = _config_bytes(record)
    layers = [(TREE_MEDIA_TYPE, _tree_tar_gz(Path(root)))]
    if not tree_only:
        layers += [
            (RECORD_MEDIA_TYPE, bytes(record_json)),
            (SIGNATURE_MEDIA_TYPE, _signature_bytes(signature)),
        ]
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "artifactType": ARTIFACT_TYPE,
        "config": _descriptor(CONFIG_MEDIA_TYPE, config),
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


def _referrers_tag(digest: str) -> str:
    """Return the fallback referrers tag of a manifest digest."""
    return f"sha256-{digest.split(':', 1)[1]}"


def _fetch_blob(
    base: str,
    repository: str,
    descriptor: dict[str, Any],
    *,
    access: HttpAccess | None = None,
    scope: str = "",
) -> bytes:
    """Download a blob and verify its size and digest.

    The body is streamed and the download stops once it exceeds the
    descriptor's size.
    """
    digest = descriptor["digest"]
    response = _request(
        "GET",
        _blob_url(base, repository, digest),
        follow_redirects=True,
        access=access,
        scope=scope or _pull_scope(repository),
        max_bytes=descriptor["size"],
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
        repository: Repository path, e.g. ``acme/catalogue``.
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


def pull_oci(
    registry: str,
    repository: str,
    reference: str,
    dest: Path,
    *,
    access: HttpAccess | None = None,
) -> ReleaseBundle:
    """Pull a catalogue artifact and unpack it.

    Every blob's size and sha256 are checked against its manifest descriptor
    before the tree is extracted.  A tree-only artifact (config plus one
    :data:`TREE_MEDIA_TYPE` layer) gives a bundle whose ``record_json`` is
    ``b""`` and whose ``signature`` is ``""``; its record comes from a release
    referrer (:func:`list_referrers`).

    Args:
        registry: Registry base URL.
        repository: Repository path.
        reference: Tag or ``sha256:<hex>`` manifest digest.
        dest: Directory to extract into; the tree goes in ``dest/tree``.
        access: Credentials and host limits.

    Returns:
        The extracted tree, signed record bytes and signature.

    Raises:
        DistributionError: If the URL is not allowed, a blob does not match
            its descriptor, or the artifact is not a catalogue release.
    """
    access = access if access is not None else HttpAccess()
    base = _registry_base(registry)
    repository_path = _repository_path(repository)
    _manifest_bytes, manifest, _media_type = _get_manifest(
        base, repository_path, reference, access=access
    )
    descriptors = _manifest_descriptors(manifest)
    layers = manifest["layers"]
    full = [TREE_MEDIA_TYPE, RECORD_MEDIA_TYPE, SIGNATURE_MEDIA_TYPE]
    expected = full if len(layers) != 1 else [TREE_MEDIA_TYPE]
    if len(layers) != len(expected):
        raise DistributionError(
            f"catalogue artifact must have {len(full)} layers, or 1 for a "
            f"tree-only artifact, found {len(layers)}"
        )
    for index, (descriptor, media_type) in enumerate(zip(layers, expected)):
        if descriptor.get("mediaType") != media_type:
            raise DistributionError(
                f"catalogue artifact layer {index}: expected {media_type!r}, "
                f"found {descriptor.get('mediaType')!r}"
            )

    # The config is part of the artifact's identity; verify it even though
    # the record carries the same information.
    _fetch_blob(base, repository_path, descriptors[0], access=access)
    tree_data = _fetch_blob(base, repository_path, descriptors[1], access=access)
    record_json = b""
    signature = ""
    if len(layers) == len(full):
        record_json = _fetch_blob(base, repository_path, descriptors[2], access=access)
        signature_data = _fetch_blob(
            base, repository_path, descriptors[3], access=access
        )
        try:
            signature = signature_data.decode("utf-8").strip()
        except UnicodeDecodeError as exc:
            raise DistributionError(
                f"signature layer is not UTF-8 text: {exc}"
            ) from exc

    dest = Path(dest)
    tree = dest / "tree"
    _extract_tree_tar(tree_data, tree)
    return ReleaseBundle(tree=tree, record_json=record_json, signature=signature)


def _copy_manifest(
    src_base: str,
    src_repository: str,
    reference: str,
    dst_base: str,
    dst_repository: str,
    *,
    src_access: HttpAccess,
    dst_access: HttpAccess,
    descriptor: dict[str, Any] | None = None,
    blob_limit: int | None = None,
) -> tuple[bytes, dict[str, Any], str]:
    """Copy a manifest's blobs to the destination and return the manifest.

    With ``descriptor``, the manifest may not exceed its declared size.  With
    ``blob_limit``, a blob whose descriptor is larger is refused before it is
    downloaded.  Every blob download stops at its descriptor's size.
    """
    max_bytes = MANIFEST_LIMIT
    if descriptor is not None:
        max_bytes = min(max_bytes, descriptor["size"])
    manifest_bytes, manifest, media_type = _get_manifest(
        src_base,
        src_repository,
        reference,
        access=src_access,
        max_bytes=max_bytes,
    )
    descriptors = _manifest_descriptors(manifest)
    if blob_limit is not None:
        for item in descriptors:
            if item["size"] > blob_limit:
                raise DistributionError(
                    f"manifest {reference}: blob {item['digest']} is larger "
                    f"than {blob_limit} bytes"
                )
    blobs = [
        (item, _fetch_blob(src_base, src_repository, item, access=src_access))
        for item in descriptors
    ]
    for item, data in blobs:
        _ensure_blob(dst_base, dst_repository, item["digest"], data, access=dst_access)
    return manifest_bytes, manifest, media_type


def copy_oci(
    src_registry: str,
    src_repo: str,
    reference: str,
    dst_registry: str,
    dst_repo: str,
    tag: str,
    *,
    referrers: bool = False,
    access: HttpAccess | None = None,
    dst_access: HttpAccess | None = None,
) -> str:
    """Copy an artifact between registries without changing its bytes.

    The manifest and every blob are fetched from the source, verified, and
    written to the destination unchanged, so the manifest digest is the same
    on both registries.

    Args:
        src_registry: Source registry base URL.
        src_repo: Source repository path.
        reference: Source tag or manifest digest.
        dst_registry: Destination registry base URL.
        dst_repo: Destination repository path.
        tag: Destination tag.
        referrers: Also copy the artifact's release and approval referrers
            (at most :data:`MAX_REFERRERS` of each), keeping their digests.
        access: Credentials and host limits for the source; also used for
            the destination when ``dst_access`` is omitted.
        dst_access: Credentials and host limits for the destination.

    Returns:
        The unchanged manifest digest.

    Raises:
        DistributionError: If the destination is public, a URL is not
            allowed, a blob does not verify, or an upload fails.
    """
    _refuse_public_target(dst_registry)
    src_access = access if access is not None else HttpAccess()
    dst_access = dst_access if dst_access is not None else src_access
    src_base = _registry_base(src_registry)
    src_repository = _repository_path(src_repo)
    dst_base = _registry_base(dst_registry)
    dst_repository = _repository_path(dst_repo)

    manifest_bytes, _manifest, media_type = _copy_manifest(
        src_base,
        src_repository,
        reference,
        dst_base,
        dst_repository,
        src_access=src_access,
        dst_access=dst_access,
    )
    digest = _put_manifest(
        dst_base, dst_repository, tag, manifest_bytes, media_type, access=dst_access
    )
    if not referrers:
        return digest
    for artifact_type in (RECORD_MEDIA_TYPE, APPROVAL_MEDIA_TYPE):
        for descriptor in _list_referrers(
            src_base, src_repository, digest, artifact_type, access=src_access
        ):
            referrer_bytes, _referrer, referrer_media_type = _copy_manifest(
                src_base,
                src_repository,
                descriptor["digest"],
                dst_base,
                dst_repository,
                src_access=src_access,
                dst_access=dst_access,
                descriptor=descriptor,
                blob_limit=REFERRER_LAYER_LIMIT,
            )
            response = _put_manifest_reference(
                dst_base,
                dst_repository,
                descriptor["digest"],
                referrer_bytes,
                referrer_media_type,
                access=dst_access,
            )
            if not response.headers.get("OCI-Subject"):
                _add_to_referrers_tag(
                    dst_base,
                    dst_repository,
                    digest,
                    _referrer_descriptor(
                        referrer_bytes, referrer_media_type, artifact_type
                    ),
                    access=dst_access,
                )
    return digest


# ---------------------------------------------------------------------------
# Referrers (OCI 1.1)


def _referrer_descriptor(
    manifest_bytes: bytes, media_type: str, artifact_type: str
) -> dict[str, Any]:
    """Return the index descriptor of a referrer manifest."""
    return {
        "mediaType": media_type,
        "digest": _digest(manifest_bytes),
        "size": len(manifest_bytes),
        "artifactType": artifact_type,
    }


def _parse_index(data: bytes, where: str) -> list[Any]:
    """Return the ``manifests`` list of an OCI image index."""
    try:
        index = json.loads(data)
    except ValueError as exc:
        raise DistributionError(f"{where} is not valid JSON: {exc}") from exc
    manifests = index.get("manifests") if isinstance(index, dict) else None
    if not isinstance(manifests, list):
        raise DistributionError(f"{where} has no manifests list")
    return manifests


def _list_referrers(
    base: str,
    repository: str,
    digest: str,
    artifact_type: str,
    *,
    access: HttpAccess,
) -> list[dict[str, Any]]:
    """List referrer descriptors of ``digest`` with ``artifact_type``."""
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise DistributionError(f"invalid sha256 digest {digest!r}")
    if not isinstance(artifact_type, str) or not artifact_type:
        raise DistributionError("an artifact type is required")
    scope = _pull_scope(repository)
    query = urlencode({"artifactType": artifact_type})
    response = _request(
        "GET",
        f"{base}/v2/{repository}/referrers/{digest}?{query}",
        allowed=(200, 404),
        headers={"Accept": INDEX_MEDIA_TYPE},
        access=access,
        scope=scope,
        max_bytes=REFERRER_INDEX_LIMIT,
    )
    where = f"referrers of {digest}"
    if response.status_code == 404:
        # No referrers API: read the fallback tag schema instead.
        response = _request(
            "GET",
            _manifest_url(base, repository, _referrers_tag(digest)),
            allowed=(200, 404),
            headers={"Accept": INDEX_MEDIA_TYPE},
            access=access,
            scope=scope,
            max_bytes=REFERRER_INDEX_LIMIT,
        )
        if response.status_code == 404:
            return []
        where = f"referrers tag {_referrers_tag(digest)}"
    found: list[dict[str, Any]] = []
    for entry in _parse_index(response.content, where):
        if not isinstance(entry, dict) or entry.get("artifactType") != artifact_type:
            continue
        if entry.get("mediaType") != MANIFEST_MEDIA_TYPE:
            continue
        try:
            _check_descriptor(entry, where)
        except DistributionError:
            continue
        found.append(entry)
        if len(found) == MAX_REFERRERS:
            break
    return found


def manifest_digest(
    registry: str,
    repository: str,
    reference: str,
    *,
    access: HttpAccess | None = None,
) -> str:
    """Return the digest of the manifest ``reference`` names.

    Args:
        registry: Registry base URL.
        repository: Repository path.
        reference: Tag or ``sha256:<hex>`` manifest digest.
        access: Credentials and host limits.

    Returns:
        ``sha256:<hex>`` of the manifest bytes the registry serves.

    Raises:
        DistributionError: If the URL is not allowed, the manifest is
            missing or invalid, or a digest reference does not match.
    """
    data, _manifest, _media_type = _get_manifest(
        _registry_base(registry),
        _repository_path(repository),
        reference,
        access=access if access is not None else HttpAccess(),
    )
    return _digest(data)


def list_referrers(
    registry: str,
    repository: str,
    digest: str,
    artifact_type: str,
    access: HttpAccess | None = None,
) -> list[dict[str, Any]]:
    """List the referrers of a manifest that have ``artifact_type``.

    Uses the OCI 1.1 referrers API and falls back to the ``sha256-<hex>``
    index tag when the registry answers 404.  Only image-manifest descriptors
    with a valid digest and size are kept, at most :data:`MAX_REFERRERS`.

    Args:
        registry: Registry base URL.
        repository: Repository path.
        digest: The subject manifest digest, ``sha256:<hex>``.
        artifact_type: e.g. :data:`RECORD_MEDIA_TYPE` or
            :data:`APPROVAL_MEDIA_TYPE`.
        access: Credentials and host limits.

    Returns:
        The matching descriptors, in the registry's order.

    Raises:
        DistributionError: If the URL is not allowed, the digest is invalid,
            or the registry's answer is not an image index.
    """
    return _list_referrers(
        _registry_base(registry),
        _repository_path(repository),
        digest,
        artifact_type,
        access=access if access is not None else HttpAccess(),
    )


def pull_referrer(
    registry: str,
    repository: str,
    digest: str,
    artifact_type: str = "",
    access: HttpAccess | None = None,
) -> tuple[bytes, str]:
    """Pull a referrer's payload and signature.

    The referrer manifest has two layers, ``[payload, signature]``; each is
    checked against its descriptor and limited to
    :data:`REFERRER_LAYER_LIMIT` bytes.

    Args:
        registry: Registry base URL.
        repository: Repository path.
        digest: The referrer manifest digest.
        artifact_type: When set, the manifest's ``artifactType`` must match.
        access: Credentials and host limits.

    Returns:
        The payload bytes and the base64 signature.

    Raises:
        DistributionError: If the manifest or a layer does not verify, is too
            large, or does not have the referrer shape.
    """
    access = access if access is not None else HttpAccess()
    base = _registry_base(registry)
    repository_path = _repository_path(repository)
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise DistributionError(f"invalid sha256 digest {digest!r}")
    manifest_bytes, manifest, _media_type = _get_manifest(
        base,
        repository_path,
        digest,
        access=access,
        max_bytes=REFERRER_LAYER_LIMIT,
    )
    if artifact_type and manifest.get("artifactType") != artifact_type:
        raise DistributionError(
            f"referrer {digest}: artifactType is "
            f"{manifest.get('artifactType')!r}, expected {artifact_type!r}"
        )
    layers = manifest["layers"]
    if len(layers) != 2:
        raise DistributionError(
            f"referrer {digest} must have 2 layers, found {len(layers)}"
        )
    if layers[1].get("mediaType") != SIGNATURE_MEDIA_TYPE:
        raise DistributionError(
            f"referrer {digest} layer 1: expected {SIGNATURE_MEDIA_TYPE!r}, "
            f"found {layers[1].get('mediaType')!r}"
        )
    for index, descriptor in enumerate(layers):
        if descriptor["size"] > REFERRER_LAYER_LIMIT:
            raise DistributionError(
                f"referrer {digest} layer {index} is larger than 1 MiB"
            )
    payload = _fetch_blob(base, repository_path, layers[0], access=access)
    signature_data = _fetch_blob(base, repository_path, layers[1], access=access)
    try:
        signature = signature_data.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise DistributionError(f"signature layer is not UTF-8 text: {exc}") from exc
    return payload, signature


def _add_to_referrers_tag(
    base: str,
    repository: str,
    subject_digest: str,
    descriptor: dict[str, Any],
    *,
    access: HttpAccess,
) -> None:
    """Add ``descriptor`` to the subject's ``sha256-<hex>`` index tag."""
    tag = _referrers_tag(subject_digest)
    response = _request(
        "GET",
        _manifest_url(base, repository, tag),
        allowed=(200, 404),
        headers={"Accept": INDEX_MEDIA_TYPE},
        access=access,
        scope=_push_scope(repository),
        max_bytes=REFERRER_INDEX_LIMIT,
    )
    manifests: list[Any] = []
    if response.status_code == 200:
        manifests = _parse_index(response.content, f"referrers tag {tag}")
    if any(
        isinstance(entry, dict) and entry.get("digest") == descriptor["digest"]
        for entry in manifests
    ):
        return
    index = {
        "schemaVersion": 2,
        "mediaType": INDEX_MEDIA_TYPE,
        "manifests": [*manifests, descriptor],
    }
    _put_manifest_reference(
        base,
        repository,
        tag,
        _canonical_json(index),
        INDEX_MEDIA_TYPE,
        access=access,
    )


def push_referrer(
    registry: str,
    repository: str,
    subject_digest: str,
    artifact_type: str,
    payload: bytes,
    payload_media_type: str,
    signature: str,
    access: HttpAccess | None = None,
) -> str:
    """Push a signed payload as a referrer of ``subject_digest``.

    The referrer manifest has ``artifactType``, the empty config, the layers
    ``[payload, signature]`` and a ``subject`` naming the manifest.  When the
    registry does not report ``OCI-Subject`` (no referrers API), the
    ``sha256-<hex>`` index tag of the subject is updated too.

    Args:
        registry: Registry base URL.
        repository: Repository path; the subject must be in it.
        subject_digest: The subject manifest digest.
        artifact_type: e.g. :data:`RECORD_MEDIA_TYPE` for a release record or
            :data:`APPROVAL_MEDIA_TYPE` for an approval.
        payload: The signed bytes.
        payload_media_type: The payload layer's media type.
        signature: The base64 signature over ``payload``.
        access: Credentials and host limits.

    Returns:
        The referrer manifest digest.

    Raises:
        DistributionError: If the registry is public or not allowed, the
            subject is missing, a layer is larger than 1 MiB, or an upload
            fails.
    """
    _refuse_public_target(registry)
    access = access if access is not None else HttpAccess()
    base = _registry_base(registry)
    repository_path = _repository_path(repository)
    if not isinstance(subject_digest, str) or not _DIGEST_RE.fullmatch(subject_digest):
        raise DistributionError(f"invalid sha256 digest {subject_digest!r}")
    for name, value in (
        ("artifact type", artifact_type),
        ("payload media type", payload_media_type),
    ):
        if not isinstance(value, str) or not value:
            raise DistributionError(f"a {name} is required")
    payload = bytes(payload)
    signature_data = _signature_bytes(signature)
    for name, data in (("payload", payload), ("signature", signature_data)):
        if len(data) > REFERRER_LAYER_LIMIT:
            raise DistributionError(f"referrer {name} is larger than 1 MiB")

    subject_bytes, _subject, subject_media_type = _get_manifest(
        base,
        repository_path,
        subject_digest,
        access=access,
        scope=_push_scope(repository_path),
    )
    manifest = {
        "schemaVersion": 2,
        "mediaType": MANIFEST_MEDIA_TYPE,
        "artifactType": artifact_type,
        "config": _descriptor(EMPTY_MEDIA_TYPE, _EMPTY_CONFIG),
        "layers": [
            _descriptor(payload_media_type, payload),
            _descriptor(SIGNATURE_MEDIA_TYPE, signature_data),
        ],
        "subject": {
            "mediaType": subject_media_type,
            "digest": subject_digest,
            "size": len(subject_bytes),
        },
    }
    manifest_bytes = _canonical_json(manifest)
    for data in (_EMPTY_CONFIG, payload, signature_data):
        _ensure_blob(base, repository_path, _digest(data), data, access=access)
    digest = _digest(manifest_bytes)
    response = _put_manifest_reference(
        base,
        repository_path,
        digest,
        manifest_bytes,
        MANIFEST_MEDIA_TYPE,
        access=access,
    )
    if not response.headers.get("OCI-Subject"):
        _add_to_referrers_tag(
            base,
            repository_path,
            subject_digest,
            _referrer_descriptor(manifest_bytes, MANIFEST_MEDIA_TYPE, artifact_type),
            access=access,
        )
    return digest
