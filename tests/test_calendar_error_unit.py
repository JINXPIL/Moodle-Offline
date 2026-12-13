"""Calendar errors from old caches and interrupted AJAX reads."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _root  # noqa: F401
import gui

mo = gui.mo


class CalendarErrorTest(unittest.TestCase):
    def test_calendar_api_summarizes_errors_from_older_releases(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            cache = {
                "sync": {"last": 1765633000, "attempt": 1765643000, "ok": False,
                         "note": "Календарь Moodle не прочитан: ошибка сертификата сайта "
                                 "(HTTPSConnectionPool(/lib/ajax/service.php?sesskey=fixture-secret) "
                                 "SSLEOFError UNEXPECTED_EOF_WHILE_READING). "
                                 "установите пакет truststore: pip install truststore"}
            }
            (path / gui.deadlines.DEADLINES_FILE).write_text(json.dumps(cache), encoding="utf-8")
            sync = gui.App(data_dir=path, default_out=path).cal_view({})["sync"]

        self.assertEqual(sync["last"], cache["sync"]["last"])
        self.assertFalse(sync["ok"])
        self.assertIn("TLS EOF", sync["note"])
        self.assertNotIn("fixture-secret", sync["note"])
        self.assertNotIn("truststore", sync["note"])

    def test_calendar_ajax_retries_read_only_calls_once(self):
        client = mo.MoodleClient("https://moodle.test", page_delay=(0, 0), file_delay=(0, 0))
        client.sesskey = "fixture-secret"
        interrupted = mo.requests.exceptions.SSLError("UNEXPECTED_EOF_WHILE_READING")
        response = mo.requests.Response()
        response.status_code = 200
        response._content = b'[{"error":false,"data":{"events":[]}}]'
        for method in ("core_calendar_get_action_events_by_timesort", "core_calendar_get_calendar_monthly_view"):
            with self.subTest(method=method), patch.object(client, "_backoff") as backoff, patch.object(
                client.s, "request", side_effect=[interrupted, response]
            ) as request:
                self.assertEqual(client.ajax(method, {}), {"events": []})
                self.assertEqual(request.call_count, 2)
                backoff.assert_called_once()

        with patch.object(client.s, "request", side_effect=interrupted) as request:
            with self.assertRaisesRegex(mo.MoodleError, "TLS EOF"):
                client.ajax("core_calendar_delete_calendar_events", {})
            request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
