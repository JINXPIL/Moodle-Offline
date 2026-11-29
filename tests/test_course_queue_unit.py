"""Course downloads added from the GUI run in order through the normal worker."""
import os
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import _root

data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["MOODLE_OFFLINE_DATA"] = data.name

import gui


class CourseQueueTest(unittest.TestCase):
    def setUp(self):
        self.app = gui.App()
        self.app.client = SimpleNamespace()
        self.app.login_state = "ok"
        self.app.courses = [gui.mo.Course(cid) for cid in range(1, 5)]
        self.app.settings["search"] = {"auto": False}
        self.started = {cid: threading.Event() for cid in range(1, 5)}
        self.release = {cid: threading.Event() for cid in range(1, 5)}
        self.calls = []
        self.enterContext(patch.object(gui.mo, "notify"))
        self.enterContext(patch.object(gui.mo, "run_job", side_effect=self.download))
        self.addCleanup(self.finish)

    def finish(self):
        self.app.stop_downloads()
        for event in self.release.values():
            event.set()
        if self.app.job_thread:
            self.app.job_thread.join(5)

    def download(self, _client, courses, opts, _reporter, control):
        ids = [course.id for course in courses]
        self.calls.append((ids, opts.sync))
        self.started[ids[0]].set()
        if not self.release[ids[0]].wait(5):
            raise RuntimeError("test did not release the download")
        return gui.mo.JobResult(aborted="stopped" if control.stopped else None)

    def request(self, ids, **params):
        result = self.app.request_download({"course_ids": ids, **params})
        self.assertTrue(result["ok"], result)
        return result

    def wait_for(self, cid):
        self.assertTrue(self.started[cid].wait(5), f"course {cid} did not start")

    def test_queue_runs_in_order_and_ignores_existing_selections(self):
        self.request([1])
        self.wait_for(1)
        self.app.control.pause()
        self.assertEqual(self.app.job_status(), "paused")
        self.assertEqual(self.request([1, 2, 2], sync=True)["queued_courses"], [2])
        self.assertEqual(self.request([1, 2, 3])["queued_courses"], [2, 3])
        self.assertEqual(self.request([1, 2, 3])["added"], 0)
        self.assertEqual(self.calls, [([1], False)])
        self.app.control.resume()
        self.release[1].set()
        self.wait_for(2)
        self.assertEqual(self.request([1, 2, 3, 4])["queued_courses"], [3, 4])
        self.release[2].set()
        self.wait_for(3)
        self.release[3].set()
        self.wait_for(4)
        self.release[4].set()
        self.app.job_thread.join(5)
        self.assertEqual(self.app.download_queue_info()["scheduled_courses"], [])
        self.assertEqual(self.calls, [([1], False), ([2], True), ([3], False), ([4], False)])

    def test_stop_clears_waiting_courses(self):
        self.request([1])
        self.wait_for(1)
        self.request([2])
        self.app.stop_downloads()
        self.assertEqual(self.app.download_queue_info()["queued_courses"], [])
        self.assertEqual(self.app.job_status(), "stopping")
        self.release[1].set()
        self.app.job_thread.join(5)
        self.assertEqual(self.calls, [([1], False)])

    def test_offline_start_keeps_the_original_selection(self):
        self.app.net["status"] = "down"
        self.app.settings["course_ids"] = [1]
        self.assertTrue(self.request(None, wait_for_server=True)["armed"])
        self.assertEqual(self.app.download_queue_info()["armed_course_ids"], [1])
        waiting = self.request([1, 2])
        self.assertEqual(waiting["armed_course_ids"], [1])
        self.assertEqual(waiting["queued_courses"], [2])
        self.app.settings["course_ids"] = [3]
        self.app.net["status"] = "ok"
        self.app.on_server_up()
        self.wait_for(1)
        running = self.app.download_queue_info()
        self.assertEqual(running["armed_course_ids"], [])
        self.assertEqual(running["queued_courses"], [2])
        self.release[1].set()
        self.wait_for(2)
        self.release[2].set()
        self.app.job_thread.join(5)
        self.assertEqual(self.calls, [([1], False), ([2], False)])


if __name__ == "__main__":
    unittest.main()
