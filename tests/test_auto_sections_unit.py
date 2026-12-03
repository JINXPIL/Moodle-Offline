"""Automatic section jobs share the download worker and retry only unfinished sections."""
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import _root

data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["MOODLE_OFFLINE_DATA"] = data.name

import gui


class AutoSectionsTest(unittest.TestCase):
    def setUp(self):
        self.app = gui.App()
        self.app.settings["watch"] = {"auto": {"enabled": True, "notify_start": True,
                                              "sections": ["courses", "calendar", "schedule"]}}
        self.notify = self.enterContext(patch.object(gui.mo, "notify"))

    def run_auto(self, scheduled):
        result = self.app.auto_run(scheduled=scheduled)
        self.assertTrue(result["ok"], result)
        self.app.job_thread.join(5)
        self.assertEqual(self.app.job_state, "idle")
        return gui.watch.load_state(self.app.data_dir)["auto"]

    def test_runs_in_order_and_retries_only_failed_section(self):
        calls = []

        def update(key, _cfg):
            calls.append(key)
            self.assertEqual(self.app.job_state, "running")
            return {"ok": key != "calendar" or calls.count(key) == 2}

        with patch.object(self.app, "_auto_section", side_effect=update):
            first = self.run_auto(True)
            self.assertEqual(calls, ["courses", "calendar", "schedule"])
            self.assertEqual(first["pending_sections"], ["calendar"])
            self.assertFalse(self.app.last_result["ok"])
            second = self.run_auto(True)
            self.assertEqual(calls, ["courses", "calendar", "schedule", "calendar"])
            self.assertEqual(second["pending_sections"], [])
            self.assertTrue(self.app.last_result["ok"])
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(second["retries_used"], 1)

    def test_refreshes_course_list_and_syncs_all_selected(self):
        self.app.settings["watch"]["auto"]["sections"] = ["courses"]
        self.app.settings["watch"]["auto"]["include_hidden"] = True
        self.app.login_state = "ok"
        self.app.client = SimpleNamespace(no_wait=False, get_courses=lambda: [gui.mo.Course(11), gui.mo.Course(12, hidden=True)])
        with patch.object(gui.mo, "prepare_auto_update") as audit, patch.object(gui.mo, "run_job") as download:
            download.return_value = gui.mo.JobResult()
            self.run_auto(False)
        self.assertEqual(audit.call_args.args[1], [11, 12])
        self.assertEqual([course.id for course in download.call_args.args[1]], [11, 12])
        self.assertTrue(download.call_args.args[2].sync)
        self.assertFalse(download.call_args.args[2].calendar_on)
        self.notify.assert_not_called()

    def test_404_for_attendance_illustration_is_not_a_failed_material(self):
        processor = gui.mo.Processor.__new__(gui.mo.Processor)
        processor.rep = self.app.rep
        processor.fail = unittest.mock.Mock()
        response = gui.mo.requests.Response()
        response.status_code = 404
        error = gui.mo.requests.HTTPError(response=response)
        item = SimpleNamespace(modtype="attendance")
        url = "https://moodle.test/pluginfile.php/123/mod_attendance/intro/undraw_date_picker_gorr.png"
        with patch.object(processor, "fetch", side_effect=error):
            self.assertIsNone(processor._fetch_soft(None, item, url, None, "обложка"))
            processor.fail.assert_not_called()
            self.assertIsNone(processor._fetch_soft(None, item, url.replace(".png", ".pdf"), None, "материал"))
            processor.fail.assert_called_once()

    def test_stopping_skips_remaining_sections(self):
        def stop(_key, _cfg):
            self.app.stop_downloads()
            return {"ok": True}

        with patch.object(self.app, "_auto_section", side_effect=stop) as update:
            st = self.run_auto(True)
        self.assertEqual(update.call_count, 1)
        self.assertEqual(self.app.last_result["aborted"], "stopped")
        self.assertEqual(st["pending_sections"], [])
        self.assertFalse(st["running"])
        self.assertFalse(gui.watch.auto_retry(gui.watch.normalize(self.app.settings["watch"])["auto"], st))
        self.assertLessEqual(self.app.job_started, self.app.job_finished)
        finished = self.app.job_finished
        self.app.stop_downloads()
        self.assertEqual(self.app.job_finished, finished)


if __name__ == "__main__":
    unittest.main()
