"""Regression tests for the diagnostics and the reported auto-update failures."""
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import _root  # noqa: F401
import gui

mo = gui.mo


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_journal_survives_restart_and_rotates_with_secrets_removed(self):
        app = gui.App(data_dir=self.root, default_out=self.root)
        log = app.rep.diagnostic_log
        with patch.object(gui, "DIAGNOSTIC_LOG_MAX", log.stat().st_size + 200):
            app.rep.log("Moodle /course?id=31&sesskey=secret1&state=secret2&code_challenge=secret3")
            app.rep.log("Календарь: " + "x" * 140)
            self.assertTrue(log.with_suffix(".log.1").is_file())
        text = gui.GuiReporter(app).diagnostic_text()
        self.assertIn("/course?id=31&sesskey=…", text)
        self.assertIn("Календарь:", text)
        for value in ("secret1", "secret2", "secret3"):
            self.assertNotIn(value, text)
        self.assertIn("sesskey=…", app.rep.snapshot(0)["lines"][-2]["msg"])

    def test_tls_disconnect_and_certificate_validation_have_distinct_messages(self):
        error = mo.requests.exceptions.SSLError(
            "HTTPSConnectionPool /login?nonce=sample (SSLEOFError: UNEXPECTED_EOF_WHILE_READING)"
        )
        self.assertIn("TLS EOF", mo.describe_error(error))
        self.assertNotIn("sample", mo.describe_error(error))
        self.assertIn("сертификат", mo.describe_error(ssl.SSLCertVerificationError("expired")))
        self.assertNotIn("сертификат", mo.describe_error(mo.requests.exceptions.SSLError("handshake failure")))

    def test_tls_retry_is_limited_to_read_only_requests(self):
        client = mo.MoodleClient("https://moodle.test")
        error = mo.requests.exceptions.SSLError("UNEXPECTED_EOF_WHILE_READING")
        response = mo.requests.Response()
        response.status_code = 200
        with patch.object(client, "_backoff") as backoff, patch.object(
            client.s, "request", side_effect=[error, response]
        ) as request:
            self.assertIs(client.request("GET", "https://moodle.test/login"), response)
        self.assertEqual(request.call_count, 2)
        backoff.assert_called_once()
        with patch.object(client.s, "request", side_effect=error) as request:
            with self.assertRaisesRegex(mo.MoodleError, "TLS EOF"):
                client.request("POST", "https://moodle.test/login")
        request.assert_called_once()

    def test_archive_is_local_work_in_android_notification(self):
        app = gui.App(data_dir=self.root, default_out=self.root)
        event = Mock()
        event.wait.side_effect = [False, True]
        app.android_download_done = event
        app.job_state = "running"
        app.rep.file_start(mo.ARCHIVE_STEP, None)
        app.rep.file["_last_rx"] -= 25
        app.rep.overall = lambda: {"pct": 70, "speed": 1200}
        with patch.object(gui.android, "download_status") as status, \
                patch.object(gui.android, "download_restriction") as restriction:
            app._android_download_progress(event, "Загрузка")
        restriction.assert_not_called()
        status.assert_called_once_with("Загрузка", f"70% · 0 Б/с · {mo.ARCHIVE_STEP}", 70)

    def test_search_without_changes_is_a_successful_auto_section(self):
        app = gui.App(data_dir=self.root, default_out=self.root)
        app.settings["watch"] = {"auto": {"enabled": True, "sections": ["search"]}}
        # The index's 'ok' is an extraction count, not the success flag for the job.
        with patch.object(mo, "search_pass", return_value={"files": 777, "ok": 0, "stopped": False, "secs": 1.0}):
            self.assertTrue(app.auto_run(scheduled=False)["ok"])
            app.job_thread.join(5)
        self.assertFalse(app.job_thread.is_alive())
        self.assertIs(app.search_last["ok"], True)
        self.assertEqual(app.search_last["indexed"], 0)
        self.assertTrue(app.last_result["ok"])
        self.assertEqual(gui.watch.load_state(app.data_dir)["auto"]["pending_sections"], [])


if __name__ == "__main__":
    unittest.main()
