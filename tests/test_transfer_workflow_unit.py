"""Transfer preview and independent uploads use the existing transfer plan."""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _root  # noqa: F401
import gui

transfer = gui.transfer


class TransferWorkflowTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.app = gui.App(data_dir=self.root / "profile", default_out=self.root / "dest")

    def test_preview_reads_the_sender_without_creating_received_files(self):
        source = self.root / "source"
        material = source / "Курс" / "Лекция.txt"
        material.parent.mkdir(parents=True)
        material.write_bytes(b"lecture")
        sender = transfer.Sender(source, self.root / "source-profile", ["materials"], {}, bind="127.0.0.1")
        self.addCleanup(sender.stop)
        sender.start()
        result = self.app.transfer_preview(f"http://127.0.0.1:{sender.port}/{sender.code}/", ["materials"], False)
        self.assertTrue(result["ok"], result)
        self.assertEqual((result["files"], result["bytes"]), (1, 7))
        self.assertFalse((self.root / "dest" / "Курс" / "Лекция.txt").exists())

    def test_selecting_network_address_keeps_code_and_avoids_rescanning(self):
        source = self.root / "source"
        sender = transfer.Sender(source, self.root / "profile", ["materials"], {}, bind="127.0.0.1")
        self.addCleanup(sender.stop)
        sender.start()
        self.app.tr_sender = sender
        with patch.object(transfer, "local_ips", return_value=["192.168.10.2", "192.168.12.2"]), \
                patch.object(transfer, "inventory") as inventory:
            selected = self.app.transfer_address("192.168.12.2")
            self.assertTrue(selected["ok"], selected)
            info = selected["state"]["sender"]
            self.assertEqual(info["ip"], "192.168.12.2")
            self.assertEqual(info["code"], transfer.show_code(sender.code))
            self.assertIsNone(self.app.transfer_state(include_inventory=False)["cats"])
            inventory.assert_not_called()

    def test_import_uses_a_unique_file_and_discards_failed_uploads(self):
        app = self.app
        with patch.object(transfer, "read_archive_manifest", return_value={"cats": {}}), \
                patch.object(app, "start_job", return_value={"ok": True}) as start:
            self.assertTrue(app.transfer_upload(io.BytesIO(b"first"), 5, ["materials"], False)["ok"])
            self.assertTrue(app.transfer_upload(io.BytesIO(b"second"), 6, ["notes"], False)["ok"])
            first, second = [Path(c.args[0]["file"]) for c in start.call_args_list]
            self.assertNotEqual(first, second)
            self.assertEqual(first.read_bytes(), b"first")
            self.assertEqual(second.read_bytes(), b"second")
        self.assertFalse(app.transfer_upload(io.BytesIO(b"short"), 9, ["notes"], False)["ok"])
        self.assertEqual(set(app.data_dir.glob("incoming-transfer-*")), {first, second})


if __name__ == "__main__":
    unittest.main()
