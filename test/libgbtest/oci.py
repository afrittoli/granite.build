# SPDX-License-Identifier: Apache-2.0

"""An in-process OCI registry for the catalogue distribution tests.

:class:`FakeRegistry` speaks enough of the OCI distribution API for
:mod:`gbcommon.catalogue.distribution`: blobs, monolithic uploads, manifests,
the OCI 1.1 referrers API (switchable off), Basic auth, Bearer auth with a
token realm, and blob downloads redirected to a second host.

It can be used two ways:

* Called directly in place of ``distribution._request``
  (``monkeypatch.setattr(distribution, "_request", registry)``).  Auth and
  redirects are not exercised then, because ``_request`` is replaced.
* Installed below ``_request`` with :func:`serve`, which replaces
  ``requests.Session`` in the distribution module with a session that routes
  each URL to the registry owning its host.  This runs ``_request`` itself,
  including challenges, token exchange and redirects.

Only :class:`FakeRegistryServer` opens a socket, on the loopback interface.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests

import gbcommon.catalogue.distribution as distribution
from gbcommon.catalogue.distribution import (
    INDEX_MEDIA_TYPE,
    MANIFEST_MEDIA_TYPE,
    DistributionError,
)

_DIGEST = r"sha256:[0-9a-f]{64}"


class FakeResponse:
    """The slice of ``requests.Response`` used by the distribution module."""

    def __init__(
        self,
        status_code: int,
        content: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._content = content
        self._content_consumed = False
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})
        # Bytes handed out by iter_content, to check that a streamed read
        # stopped early.
        self.bytes_streamed = 0
        self.closed = False

    @property
    def content(self) -> bytes:
        return self._content

    @property
    def text(self) -> str:
        return self._content.decode("utf-8", "replace")

    def iter_content(self, chunk_size: int = 1) -> Iterator[bytes]:
        for start in range(0, len(self._content), chunk_size):
            chunk = self._content[start : start + chunk_size]
            self.bytes_streamed += len(chunk)
            yield chunk

    def close(self) -> None:
        self.closed = True


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeRegistry:
    """A dict-backed OCI registry speaking the distribution API.

    Args:
        base: The registry's base URL; its host routes requests here under
            :func:`serve`.
        referrers_api: Serve ``/v2/<repo>/referrers/<digest>`` and report
            ``OCI-Subject``; when false the endpoint answers 404.
        auth: ``None`` (open), ``"basic"`` or ``"bearer"``.
        username: The accepted user name (basic auth, and the token realm).
        password: The accepted password.
        anonymous_pull: With ``"bearer"``, issue pull-only tokens to
            anonymous token requests.
        realm: Base URL of the token service (``<realm>/token``).
        blob_host: When set, blob GETs redirect to this base URL, which
            serves them without auth.
    """

    def __init__(
        self,
        base: str = "https://registry.example",
        *,
        referrers_api: bool = True,
        auth: str | None = None,
        username: str = "",
        password: str = "",
        anonymous_pull: bool = False,
        realm: str = "https://auth.example",
        blob_host: str = "",
    ) -> None:
        self.base = base.rstrip("/")
        self.referrers_api = referrers_api
        self.auth = auth
        self.username = username
        self.password = password
        self.anonymous_pull = anonymous_pull
        self.realm = realm.rstrip("/")
        self.blob_host = blob_host.rstrip("/")
        self.blobs: dict[str, bytes] = {}
        self.manifests: dict[tuple[str, str], bytes] = {}
        self.media_types: dict[tuple[str, str], str] = {}
        self.uploads: dict[str, bytes] = {}
        self.tokens: dict[str, set[tuple[str, str]]] = {}
        # (method, url, headers) of every request routed here.
        self.log: list[tuple[str, str, dict[str, str]]] = []
        # The response to each logged request, in the same order.
        self.responses: list[FakeResponse] = []

    # -- hosts ---------------------------------------------------------------

    def netlocs(self) -> set[str]:
        """The ``host[:port]`` values this registry answers under :func:`serve`."""
        found = {urlsplit(self.base).netloc, urlsplit(self.realm).netloc}
        if self.blob_host:
            found.add(urlsplit(self.blob_host).netloc)
        return found

    def requests_to(self, base: str) -> list[tuple[str, str, dict[str, str]]]:
        """The logged requests whose URL starts with ``base``."""
        return [entry for entry in self.log if entry[1].startswith(base)]

    # -- entry points --------------------------------------------------------

    def __call__(
        self,
        method: str,
        url: str,
        *,
        allowed: Iterable[int] = (200,),
        **kwargs: Any,
    ) -> FakeResponse:
        """Stand in for ``distribution._request``: raise on unexpected status."""
        headers = dict(kwargs.get("headers") or {})
        response = self.route(method, url, headers, kwargs.get("data", b""))
        if response.status_code not in tuple(allowed):
            raise DistributionError(
                f"{method} {url}: HTTP {response.status_code}: {response.text}"
            )
        return response

    def route(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        data: Any = b"",
    ) -> FakeResponse:
        """Answer one HTTP request addressed to any of this registry's hosts."""
        self.log.append((method, url, dict(headers)))
        parts = urlsplit(url)
        if self.blob_host and url.startswith(self.blob_host + "/"):
            response = self._blob_host(method, parts.path)
        elif url.startswith(self.realm + "/"):
            response = self._token(parts, headers)
        else:
            response = self._registry(method, url, headers, data)
        self.responses.append(response)
        return response

    # -- auth ----------------------------------------------------------------

    def _basic_ok(self, headers: dict[str, str]) -> bool:
        raw = f"{self.username}:{self.password}".encode()
        expected = "Basic " + base64.b64encode(raw).decode()
        return _header(headers, "Authorization") == expected

    def _token(self, parts: Any, headers: dict[str, str]) -> FakeResponse:
        if parts.path != urlsplit(self.realm + "/token").path:
            return FakeResponse(404)
        query = parse_qs(parts.query)
        scope = query.get("scope", [""])[0]
        match = re.fullmatch(r"repository:(.+):([a-z,]+)", scope)
        if not match:
            return FakeResponse(400, b'{"error":"bad scope"}')
        repo, actions = match.group(1), match.group(2).split(",")
        authenticated = bool(self.username) and self._basic_ok(headers)
        if not authenticated:
            if not self.anonymous_pull or _header(headers, "Authorization"):
                return FakeResponse(401)
            actions = [action for action in actions if action == "pull"]
        token = f"token-{len(self.tokens) + 1}"
        self.tokens[token] = {(repo, action) for action in actions}
        return FakeResponse(200, json.dumps({"token": token}).encode())

    def _authorised(
        self, headers: dict[str, str], repo: str, action: str
    ) -> FakeResponse | None:
        """Return a 401 response, or ``None`` when the request may proceed."""
        if self.auth is None:
            return None
        if self.auth == "basic":
            if self._basic_ok(headers):
                return None
            return FakeResponse(401, headers={"WWW-Authenticate": 'Basic realm="fake"'})
        value = _header(headers, "Authorization")
        if value.startswith("Bearer "):
            grants = self.tokens.get(value[len("Bearer ") :], set())
            if (repo, action) in grants:
                return None
        challenge = (
            f'Bearer realm="{self.realm}/token",'
            f'service="{urlsplit(self.base).netloc}",'
            f'scope="repository:{repo}:{action}"'
        )
        return FakeResponse(401, headers={"WWW-Authenticate": challenge})

    # -- endpoints -----------------------------------------------------------

    def _blob_host(self, method: str, path: str) -> FakeResponse:
        match = re.fullmatch(rf"/blobs/({_DIGEST})", path)
        if method != "GET" or not match or match.group(1) not in self.blobs:
            return FakeResponse(404)
        return FakeResponse(200, self.blobs[match.group(1)])

    def _registry(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        data: Any,
    ) -> FakeResponse:
        parts = urlsplit(url)
        path = parts.path
        match = re.fullmatch(r"/v2/(.+?)/(blobs|manifests|referrers)/(.*)", path)
        if not match:
            return FakeResponse(404)
        repo, kind, rest = match.groups()
        action = "pull" if method in ("GET", "HEAD") else "push"
        refused = self._authorised(headers, repo, action)
        if refused is not None:
            return refused

        if kind == "blobs":
            return self._blobs(method, repo, rest, parts, data)
        if kind == "referrers":
            return self._referrers(method, repo, rest, parts)
        return self._manifests(method, repo, rest, headers, data)

    def _blobs(
        self, method: str, repo: str, rest: str, parts: Any, data: Any
    ) -> FakeResponse:
        if method == "HEAD" and re.fullmatch(_DIGEST, rest):
            return FakeResponse(200 if rest in self.blobs else 404)
        if method == "GET" and re.fullmatch(_DIGEST, rest):
            if rest not in self.blobs:
                return FakeResponse(404)
            if self.blob_host:
                return FakeResponse(
                    307, headers={"Location": f"{self.blob_host}/blobs/{rest}"}
                )
            return FakeResponse(200, self.blobs[rest])
        if method == "POST" and rest == "uploads/":
            return FakeResponse(
                202, headers={"Location": f"/v2/{repo}/blobs/uploads/upload-1"}
            )
        if method == "PUT" and rest.startswith("uploads/"):
            digest = parse_qs(parts.query).get("digest", [""])[0]
            if not re.fullmatch(_DIGEST, digest):
                return FakeResponse(400, b"bad digest")
            if not isinstance(data, bytes) or _digest(data) != digest:
                return FakeResponse(400, b"digest mismatch")
            self.blobs[digest] = data
            return FakeResponse(201)
        return FakeResponse(405)

    def _manifests(
        self,
        method: str,
        repo: str,
        reference: str,
        headers: dict[str, str],
        data: Any,
    ) -> FakeResponse:
        key = (repo, reference)
        if method == "GET":
            if key not in self.manifests:
                return FakeResponse(404)
            body = self.manifests[key]
            return FakeResponse(
                200,
                body,
                headers={
                    "Content-Type": self.media_types.get(key, MANIFEST_MEDIA_TYPE),
                    "Docker-Content-Digest": _digest(body),
                },
            )
        if method != "PUT" or not isinstance(data, bytes):
            return FakeResponse(405)
        digest = _digest(data)
        if re.fullmatch(_DIGEST, reference) and reference != digest:
            return FakeResponse(400, b"digest mismatch")
        media_type = _header(headers, "Content-Type") or MANIFEST_MEDIA_TYPE
        for name in {reference, digest}:
            self.manifests[(repo, name)] = data
            self.media_types[(repo, name)] = media_type
        response_headers = {"Docker-Content-Digest": digest}
        subject = json.loads(data).get("subject")
        if self.referrers_api and isinstance(subject, dict):
            response_headers["OCI-Subject"] = subject.get("digest", "")
        return FakeResponse(201, headers=response_headers)

    def _referrers(
        self, method: str, repo: str, digest: str, parts: Any
    ) -> FakeResponse:
        if not self.referrers_api or method != "GET":
            return FakeResponse(404)
        wanted = parse_qs(parts.query).get("artifactType", [""])[0]
        entries = []
        seen: set[str] = set()
        for (stored_repo, _reference), body in self.manifests.items():
            if stored_repo != repo or _digest(body) in seen:
                continue
            try:
                manifest = json.loads(body)
            except ValueError:
                continue
            subject = manifest.get("subject")
            if not isinstance(subject, dict) or subject.get("digest") != digest:
                continue
            seen.add(_digest(body))
            if wanted and manifest.get("artifactType") != wanted:
                continue
            entries.append(
                {
                    "mediaType": MANIFEST_MEDIA_TYPE,
                    "digest": _digest(body),
                    "size": len(body),
                    "artifactType": manifest.get("artifactType"),
                }
            )
        index = {
            "schemaVersion": 2,
            "mediaType": INDEX_MEDIA_TYPE,
            "manifests": entries,
        }
        headers = {"Content-Type": INDEX_MEDIA_TYPE}
        if wanted:
            headers["OCI-Filters-Applied"] = "artifactType"
        return FakeResponse(200, json.dumps(index).encode(), headers=headers)


def _header(headers: dict[str, str], name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


class _RoutingSession:
    """Stand-in for ``requests.Session`` that routes URLs to fake hosts."""

    def __init__(self, routes: dict[str, Callable[..., FakeResponse]]) -> None:
        self.routes = routes
        self.trust_env = False

    def __enter__(self) -> _RoutingSession:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        netloc = urlsplit(url).netloc
        handler = self.routes.get(netloc)
        if handler is None:
            raise AssertionError(f"request to unexpected host {netloc}: {url}")
        return handler(
            method, url, dict(kwargs.get("headers") or {}), kwargs.get("data", b"")
        )


def serve(monkeypatch: Any, *registries: FakeRegistry) -> None:
    """Route the distribution module's HTTP requests to ``registries``.

    Each registry answers for its base, realm and blob hosts.  A request to
    any other host fails the test.
    """
    routes: dict[str, Callable[..., FakeResponse]] = {}
    for registry in registries:
        for netloc in registry.netlocs():
            routes[netloc] = registry.route
    monkeypatch.setattr(
        distribution.requests, "Session", lambda: _RoutingSession(routes)
    )


class FakeRegistryServer:
    """A :class:`FakeRegistry` served over HTTP on ``127.0.0.1:0``.

    For tests that run code which makes its own HTTP connections (a build
    in the integration tests).  The registry's token realm is
    ``<url>/auth``.  Use as a context manager.

    Args:
        registry_kwargs: Passed to :class:`FakeRegistry` (not ``base`` or
            ``realm``).

    Attributes:
        url: ``http://127.0.0.1:<port>``, set on entry.
        registry: The registry, set on entry.
    """

    def __init__(self, **registry_kwargs: Any) -> None:
        self._kwargs = registry_kwargs
        self.url = ""
        self.registry: FakeRegistry | None = None
        self._server: Any = None
        self._thread: Any = None

    def __enter__(self) -> FakeRegistryServer:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                data = self.rfile.read(length) if length else b""
                assert owner.registry is not None
                response = owner.registry.route(
                    self.command,
                    owner.url + self.path,
                    {key: value for key, value in self.headers.items()},
                    data,
                )
                self.send_response(response.status_code)
                for name, value in response.headers.items():
                    if name.lower() != "content-length":
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(response.content)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(response.content)

            do_GET = do_HEAD = do_PUT = do_POST = do_PATCH = do_DELETE = _answer

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self.registry = FakeRegistry(self.url, realm=f"{self.url}/auth", **self._kwargs)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="fake-registry", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
