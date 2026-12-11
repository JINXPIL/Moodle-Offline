"""Local account switching and removal, with no requests to Moodle."""
import os
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch

import _root

data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["MOODLE_OFFLINE_DATA"] = data.name

import gui


class AccountsTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.registry = gui.Accounts(self.root / "data", self.root / "downloads")
        self.enterContext(patch.object(gui, "APP", gui.make_account_app(self.registry, "default")))
        self.enterContext(patch.object(gui, "start_account_workers"))

    def action(self, name, account=None):
        result = gui.account_action(gui.APP, name, account)
        self.assertTrue(result["ok"], result)
        return gui.APP

    def test_switch_keeps_settings_sessions_and_offline_data_separate(self):
        first = gui.APP
        first.settings.update(username="one", schedule_group="ib-b-25-2-o", remember=True)
        first.save_settings()
        first.vault.save_secret({"username": "one", "cookies": [{"name": "test", "value": "one"}]})
        first.courses = [gui.mo.Course(1, "First course")]
        first.save_offline_cache()
        second = self.action("add")
        self.assertNotEqual(first.token, second.token)
        self.assertTrue(first.shutdown.is_set())
        self.assertFalse(second.load_offline_cache())
        self.assertFalse(second.vault.load_secret())
        self.assertEqual(second.own_group(), "")
        self.assertTrue(second.out_conflict(first._out()))
        second.settings.update(username="two", schedule_group="other-26-2")
        second.save_settings()
        second.courses = [gui.mo.Course(2, "Second course")]
        second.save_offline_cache()
        second.vault.save_secret({"username": "two", "cookies": [{"name": "test", "value": "two"}]})
        material = second._out() / "course.txt"
        material.parent.mkdir(parents=True)
        material.write_text("offline")
        account_id = second.account_id

        first = self.action("switch", "default")
        self.assertEqual(first.vault.load_secret()["username"], "one")
        self.assertEqual(first.own_group(), "ib-b-25-2-o")
        first.go_offline()
        self.assertEqual([c.id for c in first.courses], [1])
        self.assertTrue(first.logout()["ok"])
        self.assertFalse(first.vault.load_secret())
        self.assertEqual(first.load_offline_cache()["courses"][0]["id"], 1)

        second = self.action("switch", account_id)
        self.assertEqual(second.vault.load_secret()["username"], "two")
        self.assertEqual(second.load_offline_cache()["courses"][0]["id"], 2)
        self.assertEqual(gui.Accounts(self.registry.root, self.registry.default_out).data["active"], account_id)
        first = self.action("remove", account_id)
        self.assertEqual(first.account_id, "default")
        self.assertFalse(second.vault.load_secret())
        self.assertFalse(second.load_offline_cache())
        self.assertTrue(material.is_file())
        self.assertTrue(first.out_conflict(material.parent))
        self.assertEqual([a["id"] for a in self.registry.listing()["accounts"]], ["default"])

    def test_queued_work_blocks_switching(self):
        app = gui.APP
        app.armed = {"course_ids": [1]}
        self.assertFalse(gui.account_action(app, "add", None)["ok"])
        self.assertFalse(app.logout()["ok"])
        self.assertIs(gui.APP, app)

    def test_profile_cannot_change_login_identity(self):
        app = gui.APP
        app.settings["username"] = "one"
        error = app.login(gui.mo.DEFAULT_URL, "two", "unused", False)
        self.assertFalse(error["ok"])
        self.assertIn("другой аккаунт", error["error"])

    def test_forget_login_only_clears_the_selected_account(self):
        first = gui.APP
        first.vault.save_secret({"username": "one", "cookies": [{"name": "first"}]})
        second = self.action("add")
        second.vault.save_secret({"username": "two", "cookies": [{"name": "second"}]})
        material = second._out() / "course.txt"
        material.parent.mkdir(parents=True)
        material.write_text("offline")
        first = self.action("switch", "default")
        self.assertTrue(gui.account_action(first, "forget_login", second.account_id)["ok"])
        self.assertEqual(first.vault.load_secret()["username"], "one")
        self.assertEqual(second.vault.load_secret(), {})
        self.assertFalse(second.vault.load_settings()["remember"])
        self.assertTrue(material.is_file())
        self.assertTrue(gui.account_action(first, "remember", second.account_id, True)["ok"])
        self.assertTrue(second.vault.load_settings()["remember"])
        self.assertEqual(second.vault.load_secret(), {})

    def test_android_vault_restores_login_when_the_persisted_cookie_expired(self):
        app = gui.APP
        secret = {"username": "student", "password": "test-passphrase", "cookies": [{"name": "old"}]}
        client = Mock(base=gui.mo.DEFAULT_URL, creds=None)
        client.probe.return_value = ("ok", 0.1)
        client.verify.return_value = False
        client.export_cookies.return_value = [{"name": "renewed"}]

        def fake_keystore(data, protect):
            return bytes(byte ^ 0x55 for byte in data)

        with patch.object(gui.mo.android, "is_apk", return_value=True), \
                patch.object(gui.mo.android, "session_crypt", side_effect=fake_keystore):
            app.vault.save_secret(secret)
            raw = app.vault.secret_path.read_bytes()
            self.assertTrue(raw.startswith(b"ANDR1"))
            self.assertNotIn(b"test-passphrase", raw)
            app = gui.make_account_app(self.registry, "default")
            with patch.object(app, "new_client", return_value=client), patch.object(app, "_after_login"):
                app.try_saved_login()
            client.login.assert_called_once_with("student", "test-passphrase")
            self.assertEqual(app.vault.load_secret()["cookies"], [{"name": "renewed"}])
            with patch.object(gui.mo.android, "session_crypt", side_effect=OSError):
                with self.assertRaises(OSError):
                    app.vault.save_secret(secret)
            self.assertNotIn(b"test-passphrase", app.vault.secret_path.read_bytes())

    def test_purge_removes_only_inactive_profile_and_requires_confirmation(self):
        first = gui.APP
        first._out().mkdir()
        sentinel = first._out() / "keep.txt"
        sentinel.write_text("first")
        second = self.action("add")
        saved = second._out() / "course.txt"
        saved.parent.mkdir(parents=True)
        saved.write_text("second")
        second.save_settings()
        second.vault.save_secret({"username": "second"})
        self.assertFalse(gui.account_action(second, "purge_preview", second.account_id)["ok"])
        first = self.action("switch", "default")

        plan = gui.account_action(first, "purge_preview", second.account_id)
        self.assertEqual(plan["paths"], [str(second.data_dir.resolve())])
        self.assertFalse(gui.purge_account(first, second.account_id, "wrong")["ok"])
        self.assertTrue(saved.is_file())
        self.assertTrue(gui.purge_account(first, second.account_id, plan["confirmation"])["ok"])
        self.assertFalse(second.data_dir.exists())
        self.assertTrue(sentinel.is_file())
        self.assertEqual(self.registry.data["ids"], ["default"])

    def test_purge_preserves_other_files_in_custom_materials_folder(self):
        active = self.action("add")
        legacy = gui.mo.Vault(self.registry.root)
        out = self.root / "common"
        course = out / "Course"
        course.mkdir(parents=True)
        (course / gui.mo.COURSE_JSON).write_text('{"id":42}')
        sentinel = out / "family-documents.txt"
        sentinel.write_text("keep")
        legacy.save_settings({"out_dir": str(out)})
        root_file = self.registry.root / "gui.json"
        root_file.write_text("instance record")
        plan = gui.account_action(active, "purge_preview", "default")
        self.assertTrue(plan["ok"], plan)
        self.assertTrue(gui.purge_account(active, "default", plan["confirmation"])["ok"])
        self.assertFalse(course.exists())
        self.assertTrue(sentinel.is_file())
        self.assertTrue(root_file.is_file())
        self.assertFalse(legacy.settings_path.exists())

    def test_purge_rechecks_targets_after_preview(self):
        second = self.action("add")
        second.save_settings()
        first = self.action("switch", "default")
        plan = gui.account_action(first, "purge_preview", second.account_id)
        self.assertTrue(plan["ok"], plan)
        first._out().mkdir()
        second.settings["out_dir"] = str(first._out())
        second.save_settings()
        self.assertFalse(gui.purge_account(first, second.account_id, plan["confirmation"])["ok"])
        self.assertTrue(first._out().is_dir())
        self.assertIn(second.account_id, self.registry.data["ids"])

    def test_purge_can_retry_if_a_file_is_busy(self):
        second = self.action("add")
        second.save_settings()
        first = self.action("switch", "default")
        plan = gui.account_action(first, "purge_preview", second.account_id)
        with patch("accounts.shutil.rmtree", side_effect=PermissionError("busy")):
            self.assertFalse(gui.purge_account(first, second.account_id, plan["confirmation"])["ok"])
        self.assertIn(second.account_id, self.registry.data["ids"])
        self.assertIsNone(self.registry.purging)
        self.assertTrue(gui.purge_account(first, second.account_id, plan["confirmation"])["ok"])

    def test_purge_rejects_folder_containing_shared_program_data(self):
        active = self.action("add")
        gui.mo.Vault(self.registry.root).save_settings({"out_dir": str(self.root)})
        plan = gui.account_action(active, "purge_preview", "default")
        self.assertFalse(plan["ok"])
        self.assertTrue(self.registry.path.is_file())

    def test_switch_invalidates_previous_windows_and_keeps_launcher(self):
        token = gui.APP.token
        self.enterContext(patch.object(gui, "LAUNCH_TOKEN", "test-launcher"))
        with ThreadingHTTPServer(("127.0.0.1", 0), gui.Handler) as srv:
            thread = Thread(target=srv.serve_forever, daemon=True)
            thread.start()

            def request(path, key, payload=None):
                conn = HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                try:
                    conn.request("GET" if payload is None else "POST", path, payload, {"X-Token": key})
                    res = conn.getresponse()
                    return res.status, res.read()
                finally:
                    conn.close()

            try:
                self.assertEqual(request("/api/accounts", token)[0], 200)
                status, data = request("/api/accounts", token, b'{"action":"add"}')
                self.assertEqual(status, 200)
                new_token = json.loads(data)["token"]
                self.assertNotEqual(new_token, token)
                self.assertEqual(request("/api/accounts", token)[0], 403)
                self.assertEqual(request("/api/accounts", new_token)[0], 200)
                self.assertEqual(request("/api/accounts", "test-launcher")[0], 403)
                status, page = request("/", "test-launcher")
                self.assertEqual(status, 200)
                self.assertIn(f'window.moProfileToken="{new_token}"'.encode(), page)
            finally:
                srv.shutdown()
                thread.join(5)


if __name__ == "__main__":
    unittest.main()
