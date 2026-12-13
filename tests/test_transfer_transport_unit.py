"""Reusable transfer connections, ranged retries, and Android archive sharing."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _root  # noqa: F401
import gui

transfer = gui.transfer
mo = gui.mo


class TransferTransportTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.course = self.root / "source" / "Курс"
        self.course.mkdir(parents=True)
        self.dest = self.root / "dest"
        self.profile = self.root / "profile"

    def sender(self):
        sender = transfer.Sender(self.course.parent, self.profile, ["materials"], {}, bind="127.0.0.1")
        self.addCleanup(sender.stop)
        sender.start()
        self.base = f"http://127.0.0.1:{sender.port}/{sender.code}"
        return sender

    def receive(self):
        control = mo.Control()
        with patch.object(control, "sleep"):
            return transfer.pull(self.base, ["materials"], self.dest, self.profile, mo.Reporter(), control)

    def test_multiple_files_share_one_connection(self):
        for name in ("first.txt", "second.txt", "third.txt"):
            (self.course / name).write_bytes(name.encode())
        sender = self.sender()
        clients = []
        handle = sender._file

        def track(handler, index, head):
            clients.append(handler.client_address)
            return handle(handler, index, head)

        sender._file = track
        expires = sender.expires
        self.assertEqual(self.receive()["copied"], 3)
        self.assertEqual(len(clients), 3)
        self.assertEqual(len(set(clients)), 1)
        self.assertGreater(sender.expires, expires)

    def test_interrupted_response_reconnects_and_continues_at_the_saved_offset(self):
        data = bytes(range(256)) * 8192
        (self.course / "lecture.bin").write_bytes(data)
        sender = self.sender()
        offsets = []
        handle = sender._file

        def interrupt_once(handler, index, head):
            offsets.append(handler.headers.get("Range"))
            if len(offsets) == 1:
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(data)))
                handler.send_header("Connection", "close")
                handler.end_headers()
                handler.wfile.write(data[:transfer.CHUNK])
                handler.close_connection = True
            else:
                handle(handler, index, head)

        sender._file = interrupt_once
        self.assertEqual(self.receive()["copied"], 1)
        self.assertEqual(offsets, [None, f"bytes={transfer.CHUNK}-"])
        self.assertEqual((self.dest / "Курс" / "lecture.bin").read_bytes(), data)

    def test_android_shares_only_the_completed_archive(self):
        app = gui.App(data_dir=self.profile, default_out=self.dest)
        archive = self.dest / "Перенос" / "materials.zip"
        archive.parent.mkdir(parents=True)
        archive.touch()
        with patch.object(gui, "ANDROID", True), patch.object(gui.android, "share_file", return_value=True) as share:
            self.assertFalse(app.transfer_share_archive()["ok"])
            app.tr_last = {"ok": True, "kind": "export", "path": "Перенос/materials.zip"}
            self.assertTrue(app.transfer_share_archive()["ok"])
        share.assert_called_once_with(archive)


if __name__ == "__main__":
    unittest.main()
