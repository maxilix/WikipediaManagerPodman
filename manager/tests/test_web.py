import json
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

from app.manager import UserError
from app.web import host_without_port, kiwix_public_url, make_handler, static_file


class HostWithoutPortTest(unittest.TestCase):
    def test_name_with_port(self):
        self.assertEqual(host_without_port("server:8091"), "server")

    def test_name_without_port(self):
        self.assertEqual(host_without_port("server"), "server")

    def test_ipv4_with_port(self):
        self.assertEqual(host_without_port("192.168.1.10:8091"), "192.168.1.10")

    def test_ipv6_with_port(self):
        self.assertEqual(host_without_port("[fd00::1]:8091"), "[fd00::1]")

    def test_ipv6_without_port(self):
        self.assertEqual(host_without_port("[fd00::1]"), "[fd00::1]")

    def test_missing_header(self):
        self.assertEqual(host_without_port(None), "localhost")
        self.assertEqual(host_without_port(""), "localhost")


class KiwixPublicUrlTest(unittest.TestCase):
    def test_uses_browser_host_and_kiwix_port(self):
        self.assertEqual(kiwix_public_url("nas.lan:8091", 8090), "http://nas.lan:8090/")


class StaticFileTest(unittest.TestCase):
    def test_pages_and_assets(self):
        self.assertEqual(static_file("/").name, "index.html")
        self.assertEqual(static_file("/settings").name, "settings.html")
        self.assertEqual(static_file("/static/common.js").name, "common.js")
        self.assertEqual(static_file("/static/style.css").name, "style.css")

    def test_nothing_outside_static(self):
        for path in ("/static/../web.py", "/static/..%2Fweb.py", "/static/sub/x.js",
                     "/static/index.html", "/static/missing.js", "/web.py", "/static/"):
            with self.subTest(path=path):
                self.assertIsNone(static_file(path))


class FakeManager:
    """Just enough of Manager for the HTTP layer."""

    config = SimpleNamespace(kiwix_port=8090)

    def __init__(self):
        self.calls = []

    def view(self):
        return {"rows": [], "untracked": []}

    def health(self):
        return False, "aria2 is not running"

    def pause(self, row_id):
        self.calls.append(("pause", row_id))

    def delete(self, row_id, confirm):
        raise UserError("deletion of x.zim was not confirmed", "not_confirmed", file="x.zim")

    def update_settings(self, values):
        self.calls.append(("settings", values))
        return {"values": values}


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.manager = FakeManager()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.manager))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def request(self, path, body=None, content_type="application/json"):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def test_pages_are_served(self):
        for path, marker in (("/", b"editions.js"), ("/settings", b"settings.js")):
            status, headers, body = self.request(path)
            self.assertEqual(status, 200)
            self.assertTrue(headers["Content-Type"].startswith("text/html"))
            self.assertIn(marker, body)
        status, headers, _ = self.request("/static/common.js")
        self.assertTrue(headers["Content-Type"].startswith("text/javascript"))

    def test_info_uses_browser_host(self):
        status, _, body = self.request("/api/info")
        self.assertEqual(json.loads(body)["kiwix_url"],
                         f"http://127.0.0.1:8090/")

    def test_health_failure_is_503(self):
        status, _, body = self.request("/api/health")
        self.assertEqual(status, 503)
        self.assertFalse(json.loads(body)["ok"])

    def test_action_and_settings(self):
        self.assertEqual(self.request("/api/rows/3/pause", {})[0], 200)
        self.assertEqual(self.request("/api/settings", {"retry_minutes": 30})[0], 200)
        self.assertEqual(self.manager.calls,
                         [("pause", 3), ("settings", {"retry_minutes": 30})])

    def test_user_error_carries_code_and_params(self):
        status, _, body = self.request("/api/rows/3/delete", {"confirm": ""})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {
            "error": "deletion of x.zim was not confirmed", "code": "not_confirmed",
            "params": {"file": "x.zim"}})

    def test_post_requires_json_object(self):
        self.assertEqual(self.request("/api/rows/3/pause", {}, "text/plain")[0], 415)
        self.assertEqual(self.request("/api/settings", [1, 2])[0], 400)

    def test_unknown_paths(self):
        self.assertEqual(self.request("/nope")[0], 404)
        self.assertEqual(self.request("/api/rows/3/explode", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
