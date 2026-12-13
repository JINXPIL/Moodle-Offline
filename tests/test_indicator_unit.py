"""The configurable HTTP indicator must stay independent of Moodle availability."""
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import _root  # noqa: F401
import gui

mo = gui.mo


class IndicatorTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.app = gui.App(data_dir=self.root, default_out=self.root)

    def save_address(self, address):
        handler = gui.Handler.__new__(gui.Handler)
        handler.app = self.app
        handler.headers = {"Host": "127.0.0.1", "X-Token": self.app.token}
        handler.path = "/api/settings"
        handler._body = lambda: {"indicator_url": address}
        handler._send = lambda code, payload: payload
        return handler._do_post()

    def test_address_applies_to_the_indicator_only_and_can_be_reset(self):
        self.app.settings["username"] = "student"
        self.app.net["status"] = "down"
        self.assertTrue(self.save_address(" https://health.example.test/ping ")["ok"])
        self.assertTrue(self.app.probe_kick)
        fresh = gui.App(data_dir=self.root, default_out=self.root)
        self.assertEqual(fresh.settings["indicator_url"], "https://health.example.test/ping")
        with patch.object(mo, "probe_http_endpoint", return_value=("ok", "0.2 с", 0.2)) as probe:
            state = self.app.probe_indicator()["net"]
        probe.assert_called_once_with("https://health.example.test/ping", use_system_proxy=False)
        self.assertEqual((state["host"], state["status"], state["latency"]), ("health.example.test", "ok", 0.2))
        self.assertEqual(self.app.net["status"], "down")
        self.assertTrue(self.save_address("")["ok"])
        self.assertNotIn("host", self.app.indicator_state())
        with patch.object(self.app, "probe_moodle", return_value={"ok": True}) as moodle:
            self.assertTrue(self.app.probe_indicator()["ok"])
        moodle.assert_called_once_with(manual=True)

    def test_invalid_address_leaves_the_previous_setting_in_place(self):
        self.assertTrue(self.save_address("https://example.test/monitor")["ok"])
        for url in ("file:///tmp/status", "https://login:password@example.test/", "http://example.test:70000",
                    "https://example.test/#fragment", "example.test", "https://example.test/health\ncheck", None):
            with self.subTest(url=url):
                self.assertFalse(self.save_address(url)["ok"])
                self.assertEqual(self.app.settings["indicator_url"], "https://example.test/monitor")

    def test_actual_http_status_without_credentials_or_redirects(self):
        seen = []

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                pass

            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization"), self.headers.get("Cookie")))
                status = {"/ping?fresh=1": 204, "/redirect": 302, "/offline": 503}[self.path]
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/offline")
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                self.assertIn(mo.probe_http_endpoint(base + "/ping?fresh=1")[0], ("ok", "slow"))
                self.assertIn("HTTP 302", mo.probe_http_endpoint(base + "/redirect")[1])
                self.assertEqual(mo.probe_http_endpoint(base + "/offline")[:2], ("down", "HTTP 503"))
            finally:
                server.shutdown()
                thread.join(3)
        self.assertEqual(seen, [("/ping?fresh=1", None, None), ("/redirect", None, None), ("/offline", None, None)])


if __name__ == "__main__":
    unittest.main()
