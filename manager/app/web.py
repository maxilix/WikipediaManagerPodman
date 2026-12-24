"""HTTP server: two pages, their static files and a small JSON API (standard library).

Pages and static files (app/static/):
    GET  /                          editions page (index.html)
    GET  /settings                  settings page (settings.html)
    GET  /static/<name>.css|.js     style, scripts, translations

API:
    GET  /api/info                  kiwix-serve URL for this browser
    GET  /api/state                 rows, untracked files, upstream info, free disk space
    GET  /api/editions?project=…    latest upstream version of every edition
    GET  /api/settings              server settings, their limits, upstream status
    GET  /api/health                200 if healthy, 503 otherwise (container health check)
    POST /api/rows                  {"project", "lang", "selection", "flavour"} → add
    POST /api/rows/<id>/<action>    action: pause, resume, retry, update
    POST /api/rows/<id>/delete      {"confirm": "<exact file name>"} → delete row + files
    POST /api/untracked/adopt       {"location", "filename"} → track a file of zim/
    POST /api/untracked/delete      {"location", "filename", "confirm"} → delete it
    POST /api/settings              {"<key>": value, …} → validate, save, apply
    POST /api/upstream/refresh      refetch the download.kiwix.org listing now

Errors: {"error": "<English text>", "code": "…", "params": {…}}; the page translates
them from code + params.
"""

import json
import logging
import re
import socket
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .manager import Manager, UserError

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
PAGES = {"/": "index.html", "/settings": "settings.html"}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}
_STATIC_RE = re.compile(r"^/static/([a-z0-9_-]+\.(?:css|js))$")
_ACTION_RE = re.compile(r"^/api/rows/(\d+)/(pause|resume|retry|update|delete)$")


def host_without_port(host_header: str | None) -> str:
    """Return the host name from a Host header, without the port.

    Handles "server", "server:8091", "192.168.1.10:8091" and "[fd00::1]:8091".
    """
    host = (host_header or "").strip()
    if not host:
        return "localhost"
    if host.startswith("["):  # IPv6 literal
        end = host.find("]")
        return host[: end + 1] if end != -1 else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def kiwix_public_url(host_header: str | None, kiwix_port: int) -> str:
    """URL of kiwix-serve for the browser, using the host name it used to reach us."""
    return f"http://{host_without_port(host_header)}:{kiwix_port}/"


def static_file(path: str) -> Path | None:
    """The file served for a page or static path, or None. Only names matching
    _STATIC_RE (no "/", no "..") are looked up, inside STATIC_DIR."""
    if path in PAGES:
        return STATIC_DIR / PAGES[path]
    match = _STATIC_RE.match(path)
    if match and (STATIC_DIR / match.group(1)).is_file():
        return STATIC_DIR / match.group(1)
    return None


def make_handler(manager: Manager) -> type[BaseHTTPRequestHandler]:
    kiwix_port = manager.config.kiwix_port

    class Handler(BaseHTTPRequestHandler):
        server_version = "wikipedia-manager"

        def do_GET(self) -> None:  # noqa: N802 (stdlib naming)
            try:
                self._get(urlsplit(self.path))
            except Exception as exc:  # noqa: BLE001 – answer instead of dropping the connection
                log.exception("Error handling %s", self.path)
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def _get(self, url) -> None:
            file = static_file(url.path)
            if file is not None:
                self._send(HTTPStatus.OK, file.read_bytes(), CONTENT_TYPES[file.suffix])
            elif url.path == "/api/info":
                self._json(HTTPStatus.OK, {
                    "kiwix_url": kiwix_public_url(self.headers.get("Host"), kiwix_port)})
            elif url.path == "/api/state":
                self._json(HTTPStatus.OK, manager.view())
            elif url.path == "/api/editions":
                project = parse_qs(url.query).get("project", ["wikipedia"])[0]
                self._json(HTTPStatus.OK, manager.editions(project))
            elif url.path == "/api/settings":
                self._json(HTTPStatus.OK, manager.settings_view())
            elif url.path == "/api/health":
                ok, detail = manager.health()
                self._json(HTTPStatus.OK if ok else HTTPStatus.SERVICE_UNAVAILABLE,
                           {"ok": ok, "detail": detail})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            # Requiring JSON makes cross-site form posts impossible (CORS preflight).
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "JSON expected"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("a JSON object is expected")
                status, answer = self._post(urlsplit(self.path).path, body)
                self._json(status, answer)
            except UserError as exc:  # the page translates it from code + params
                self._json(HTTPStatus.BAD_REQUEST,
                           {"error": str(exc), "code": exc.code, "params": exc.params})
            except (ValueError, json.JSONDecodeError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": f"bad request: {exc}"})
            except Exception as exc:  # noqa: BLE001
                log.exception("Error handling %s", self.path)
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def _post(self, path: str, body: dict) -> tuple[HTTPStatus, dict]:
            if path == "/api/rows":
                row = manager.add_edition(
                    str(body.get("project", "wikipedia")), str(body.get("lang", "")),
                    str(body.get("selection", "all")), str(body.get("flavour", "")))
                return HTTPStatus.CREATED, {"id": row.id}
            if path == "/api/untracked/adopt":
                row = manager.adopt(str(body.get("location", "")),
                                    str(body.get("filename", "")))
                return HTTPStatus.CREATED, {"id": row.id}
            if path == "/api/untracked/delete":
                deleted = manager.delete_untracked(
                    str(body.get("location", "")), str(body.get("filename", "")),
                    str(body.get("confirm", "")))
                return HTTPStatus.OK, {"ok": True, "deleted": deleted}
            if path == "/api/settings":
                return HTTPStatus.OK, manager.update_settings(body)
            if path == "/api/upstream/refresh":
                return HTTPStatus.OK, manager.refresh_upstream_now()
            match = _ACTION_RE.match(path)
            if not match:
                return HTTPStatus.NOT_FOUND, {"error": "not found"}
            row_id, action = int(match.group(1)), match.group(2)
            if action == "delete":
                deleted = manager.delete(row_id, str(body.get("confirm", "")))
                return HTTPStatus.OK, {"ok": True, "deleted": deleted}
            getattr(manager, action)(row_id)
            return HTTPStatus.OK, {"ok": True}

        def _json(self, status: HTTPStatus, data: dict) -> None:
            self._send(status, json.dumps(data).encode(), "application/json")

        def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            log.debug("%s - %s", self.address_string(), format % args)

    return Handler


class DualStackServer(ThreadingHTTPServer):
    """Listen on IPv6 and IPv4 at once.

    Rootless Podman (pasta) forwards IPv6 connections as IPv6: an IPv4-only server
    makes `http://localhost:8091/` fail on hosts where localhost resolves to ::1.
    """

    address_family = socket.AF_INET6
    daemon_threads = True

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def serve(manager: Manager, port: int) -> None:
    handler = make_handler(manager)
    try:
        server: ThreadingHTTPServer = DualStackServer(("::", port), handler)
    except OSError:  # no IPv6 in this network namespace
        server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    log.info("Manager listening on port %d", port)
    server.serve_forever()
