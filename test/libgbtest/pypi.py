# SPDX-License-Identifier: Apache-2.0

"""A PEP 503 simple index on ``127.0.0.1:0`` for the catalogue tests.

:class:`PyPIServer` serves the wheels in a directory:

* ``/simple/`` lists the projects;
* ``/simple/<normalised name>/`` links each of the project's wheels as
  ``../../packages/<file>#sha256=<hex>``;
* ``/packages/<file>`` serves the bytes.

Optional basic auth answers unauthenticated requests with 401 and
``WWW-Authenticate: Basic``.  Every request is recorded with its
``Authorization`` header.  The server binds to the loopback interface only.
"""

from __future__ import annotations

import base64
import hashlib
import html
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


def normalise(name: str) -> str:
    """Return the PEP 503 normalised form of a project name."""
    return re.sub(r"[-_.]+", "-", name).lower()


class PyPIServer:
    """Serve the wheels in ``root`` as a simple index, as a context manager.

    Args:
        root: Directory holding ``*.whl`` files.
        username: When set, require basic auth with this user name.
        password: The password required with ``username``.
        fragments: Per wheel file name, the ``#sha256=`` value to advertise
            in place of the file's own digest; ``""`` advertises none.
        extra_links: Per normalised project name, raw hrefs listed before
            the project's own wheels.
        extra_files: URL path to bytes, served like ``/packages/`` files.

    Attributes:
        url: ``http://127.0.0.1:<port>``, set on entry.
        simple_url: ``<url>/simple``.
        requests: ``(path, Authorization header or "")`` per request.
    """

    def __init__(
        self,
        root: Path,
        *,
        username: str = "",
        password: str = "",
        fragments: dict[str, str] | None = None,
        extra_links: dict[str, list[str]] | None = None,
        extra_files: dict[str, bytes] | None = None,
    ) -> None:
        self.root = Path(root)
        self.username = username
        self.password = password
        self.fragments = dict(fragments or {})
        self.extra_links = dict(extra_links or {})
        self.extra_files = dict(extra_files or {})
        self.requests: list[tuple[str, str]] = []
        self.url = ""
        self.simple_url = ""
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- index content -------------------------------------------------------

    def _wheels(self) -> dict[str, list[Path]]:
        projects: dict[str, list[Path]] = {}
        for wheel in sorted(self.root.glob("*.whl")):
            projects.setdefault(normalise(wheel.name.split("-", 1)[0]), []).append(
                wheel
            )
        return projects

    def _project_page(self, project: str) -> bytes | None:
        wheels = self._wheels().get(project)
        extra = self.extra_links.get(project, [])
        if not wheels and not extra:
            return None
        links = list(extra)
        for wheel in wheels or []:
            fragment = self.fragments.get(
                wheel.name, hashlib.sha256(wheel.read_bytes()).hexdigest()
            )
            href = f"../../packages/{wheel.name}"
            if fragment:
                href += f"#sha256={fragment}"
            links.append(href)
        anchors = "\n".join(
            f'<a href="{html.escape(href)}">{html.escape(href.split("/")[-1])}</a>'
            for href in links
        )
        return f"<!DOCTYPE html><html><body>\n{anchors}\n</body></html>".encode()

    def _root_page(self) -> bytes:
        anchors = "\n".join(
            f'<a href="{name}/">{name}</a>' for name in sorted(self._wheels())
        )
        return f"<!DOCTYPE html><html><body>\n{anchors}\n</body></html>".encode()

    def _authorised(self, header: str) -> bool:
        if not self.username:
            return True
        raw = f"{self.username}:{self.password}".encode()
        return header == "Basic " + base64.b64encode(raw).decode()

    def answer(
        self, path: str, authorization: str
    ) -> tuple[int, bytes, dict[str, str]]:
        """Return ``(status, body, headers)`` for a GET of ``path``."""
        self.requests.append((path, authorization))
        if not self._authorised(authorization):
            return 401, b"unauthorised", {"WWW-Authenticate": 'Basic realm="pypi"'}
        if path in self.extra_files:
            return 200, self.extra_files[path], {}
        if path == "/simple/":
            return 200, self._root_page(), {"Content-Type": "text/html"}
        match = re.fullmatch(r"/simple/([^/]+)/", path)
        if match:
            page = self._project_page(normalise(match.group(1)))
            if page is None:
                return 404, b"not found", {}
            return 200, page, {"Content-Type": "text/html"}
        match = re.fullmatch(r"/packages/([^/]+\.whl)", path)
        if match:
            wheel = self.root / match.group(1)
            if wheel.is_file():
                return 200, wheel.read_bytes(), {}
        return 404, b"not found", {}

    # -- server --------------------------------------------------------------

    def __enter__(self) -> PyPIServer:
        index = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (http.server API)
                path = unquote(urlsplit(self.path).path)
                status, body, headers = index.answer(
                    path, self.headers.get("Authorization", "")
                )
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{port}"
        self.simple_url = f"{self.url}/simple"
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="fake-pypi", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
