"""Course downloads added from the GUI run in order through the normal worker."""
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import _root

data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["MOODLE_OFFLINE_DATA"] = data.name

import gui


class CourseQueueTest(unittest.TestCase):
    def setUp(self):
        self.app = gui.App()
        self.app.settings["out_dir"] = self.enterContext(tempfile.TemporaryDirectory())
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

    def test_android_notification_progress_and_completion(self):
        state = self.enterContext(patch.object(gui.android, "download_status"))
        notify = self.enterContext(patch.object(gui.android, "notify"))
        self.enterContext(patch.object(gui.android, "is_apk", return_value=True))
        self.request([1])
        self.wait_for(1)
        done = self.app.android_download_done
        self.assertIsNotNone(done)
        state.assert_any_call("Загрузка материалов", "0% · 0 Б/с · Подготовка", 0)
        self.release[1].set()
        self.app.job_thread.join(5)
        self.assertTrue(done.is_set())
        state.assert_called_with("", "", 0)
        self.assertEqual(notify.call_args.args[0], "Загрузка завершена")
        self.assertTrue(notify.call_args.args[1].startswith("100%"))

    def test_android_notification_tracks_auto_sections_and_waiting_network(self):
        state = self.enterContext(patch.object(gui.android, "download_status"))
        self.enterContext(patch.object(gui.android, "download_restriction", return_value=""))
        event = Mock()
        event.wait.side_effect = [False, True]
        self.app.android_download_done = event
        self.app.auto_download_progress = (1, 3)
        self.app.auto_section = "Курсы"
        self.app.job_kind = "auto"
        self.app.job_state = "running"
        self.app.job_hint = "waiting_network"
        self.app.control = gui.mo.Control()
        self.app.rep.overall = lambda: {"pct": 50, "speed": 2048}
        self.app._android_download_progress(event, "Автообновление")
        state.assert_called_once_with("Автообновление", "50% · 0 Б/с · Ожидаю сеть", 50)

    def test_android_notification_distinguishes_a_blocked_transfer(self):
        state = self.enterContext(patch.object(gui.android, "download_status"))
        restriction = self.enterContext(patch.object(gui.android, "download_restriction"))
        event = Mock()
        self.app.android_download_done = event
        self.app.job_state = "running"
        self.app.rep.file_start("Материалы.pdf", 1024)
        self.app.rep.file["_last_rx"] -= 25
        restriction.side_effect = ["", "Android ограничивает сеть в режиме сна"]
        event.wait.side_effect = [False, False, True]
        self.app._android_download_progress(event, "Загрузка материалов")
        self.assertEqual([call.args[1] for call in state.call_args_list], [
            "0% · 0 Б/с · Жду данные от Moodle",
            "0% · 0 Б/с · Android ограничивает сеть в режиме сна",
        ])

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

    def test_expired_offline_session_does_not_queue_downloads(self):
        self.app.client = None
        self.app.login_state = "offline"
        self.app.offline["need_login"] = True
        self.app.net["status"] = "down"
        with patch.object(self.app.vault, "load_secret", return_value={"cookies": ["expired"]}):
            result = self.app.request_download({"course_ids": [1], "wait_for_server": True})
        self.assertFalse(result["ok"])
        self.assertTrue(result["need_login"])
        self.assertIsNone(self.app.armed)
        self.assertEqual(self.app.job_state, "idle")

    def test_expiration_during_download_cancels_the_queue(self):
        def expire(*args):
            self.started[1].set()
            self.release[1].wait(5)
            return gui.mo.JobResult(aborted="session")

        notify = self.enterContext(patch.object(gui.android, "notify"))
        self.enterContext(patch.object(gui.android, "download_status"))
        self.enterContext(patch.object(gui.android, "is_apk", return_value=True))
        with patch.object(gui.mo, "run_job", side_effect=expire):
            self.request([1])
            self.wait_for(1)
            self.request([2])
            self.release[1].set()
            self.app.job_thread.join(5)
        self.assertEqual(self.app.job_state, "idle")
        self.assertTrue(self.app.offline["need_login"])
        self.assertEqual(self.app.last_result["aborted"], "session")
        self.assertEqual(self.app.download_queue_info()["scheduled_courses"], [])
        self.assertEqual([course.id for course in self.app.courses], [1, 2, 3, 4])
        self.assertEqual(notify.call_args.args[0], "Требуется вход в Moodle")

    def test_background_index_uses_a_separate_session_and_skips_recent_courses(self):
        self.app.client = source = Mock(base="https://moodle.example")
        source.export_cookies.return_value = [{"name": "MoodleSession", "value": "test"}]
        client = Mock(s=gui.mo.requests.Session(), _probe_s=gui.mo.requests.Session())

        def parse(course):
            course.sections = [gui.mo.Section(1, "Неделя 1", [
                gui.mo.Item("resource-1", "resource", "Лекция", description="Тема недели")])]
        client.parse_course.side_effect = parse
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.app, "new_client", return_value=client):
            self.app._data_dir = Path(tmp)
            self.app.refresh_course_structures()
            self.app.refresh_course_structures()
            course = self.app.course_structure(1)
        self.assertEqual(client.parse_course.call_count, 4)
        client.import_cookies.assert_called_with(source.export_cookies.return_value)
        self.assertFalse(course["downloaded"])
        item = course["sections"][0]["items"][0]
        self.assertEqual(item["description"], "Тема недели")
        self.assertEqual(item["files"], [])

    def test_new_outline_keeps_local_files_including_removed_materials(self):
        saved = {"sections": [{"number": 1, "items": [
            {"key": "a", "name": "Старый заголовок", "files": [{"path": "a.pdf"}]},
            {"key": "b", "files": [{"path": "b.pdf"}]},
        ]}]}
        fresh = {"updated": "10.12.2026 12:00", "sections": [{"number": 2, "items": [
            {"key": "a", "name": "Новый заголовок", "files": []},
            {"key": "c", "name": "Новое задание", "files": []},
        ]}]}
        result = self.app.merge_course_structure(saved, fresh)
        current, previous = result["sections"]
        self.assertEqual(current["items"][0]["name"], "Новый заголовок")
        self.assertEqual(current["items"][0]["files"], [{"path": "a.pdf"}])
        self.assertTrue(current["items"][1]["structure_only"])
        self.assertEqual(previous["items"], [saved["sections"][0]["items"][1]])


if __name__ == "__main__":
    unittest.main()
