import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _root  # noqa: F401
import moodle_offline as mo


class CollectionSaveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.course = Path(temp.name).resolve()
        self.root = self.course / mo.search.COURSE_COLLECTIONS / "2026-12-07_02-43-15_test"
        self.old = self.root / "ПЗ"
        self.old.mkdir(parents=True)
        (self.old / "first.pdf").write_bytes(b"first")
        (self.old / "second.pdf").write_bytes(b"second")
        self.index = self.root / mo._COLLECTION_INDEX
        self.index.write_text("ПЗ/first.pdf — раздел «Неделя», материал «ПЗ»\n", encoding="utf-8")
        self.overrides = {
            row["key"]: mo.COLLECTION_REPORTS
            for row in mo.preview_saved_collection(self.course, self.root.name, {})["folders"]["ПЗ"]
        }
        self.sections = ["К зачёту"]
        self.revision = mo.preview_saved_collection(
            self.course, self.root.name, self.overrides, sections=self.sections,
        )["revision"]

    def save(self):
        return mo.edit_saved_collection(self.course, self.root.name, self.overrides, self.revision,
                                        sections=self.sections)

    def test_saves_when_windows_denies_renaming_collection_directory(self):
        rename = os.rename

        def lock_directory(source, target):
            if self.root in (Path(source), Path(target)):
                raise PermissionError(13, "access denied", source)
            return rename(source, target)

        with patch.object(mo.os, "rename", side_effect=lock_directory):
            self.assertEqual(self.save(), self.root)
        self.assertEqual((self.root / mo.COLLECTION_REPORTS / "first.pdf").read_bytes(), b"first")
        self.assertIn(f"{mo.COLLECTION_REPORTS}/first.pdf", self.index.read_text(encoding="utf-8"))
        self.assertTrue((self.root / self.sections[0]).is_dir())

    def test_rolls_back_completed_moves_when_later_file_is_locked(self):
        rename = mo._rename_collection_file

        def lock_second_file(source, target):
            if source == self.old / "second.pdf":
                raise PermissionError(13, "sharing violation", str(source))
            return rename(source, target)

        before = self.index.read_bytes()
        with patch.object(mo, "_rename_collection_file", side_effect=lock_second_file):
            with self.assertRaisesRegex(PermissionError, r"second\.pdf"):
                self.save()
        self.assertEqual((self.old / "first.pdf").read_bytes(), b"first")
        self.assertEqual((self.old / "second.pdf").read_bytes(), b"second")
        self.assertFalse((self.root / mo.COLLECTION_REPORTS).exists())
        self.assertFalse((self.root / self.sections[0]).exists())
        self.assertEqual(self.index.read_bytes(), before)

    def test_rolls_back_moves_when_index_cannot_be_saved(self):
        before = self.index.read_bytes()
        with patch.object(mo, "write_text_atomic", side_effect=PermissionError(13, "sharing violation", str(self.index))):
            with self.assertRaisesRegex(PermissionError, mo._COLLECTION_INDEX):
                self.save()
        self.assertEqual(sorted(file.name for file in self.old.iterdir()), ["first.pdf", "second.pdf"])
        self.assertFalse((self.root / mo.COLLECTION_REPORTS).exists())
        self.assertEqual(self.index.read_bytes(), before)

    def test_saves_new_downloads_together_with_moves(self):
        source = self.course / "Лекция.pdf"
        source.write_bytes(b"new")
        course = {"sections": [{"number": 2, "name": "Неделя", "items": [
            {"name": "Лекция", "files": [{"path": source.name}]},
        ]}]}
        (self.course / ".course.json").write_text(json.dumps(course), encoding="utf-8")
        preview = mo.preview_saved_collection(self.course, self.root.name, self.overrides, check_new=True)
        row, = preview["folders"]["Лекции"]
        self.assertTrue(row["new"])
        mo.edit_saved_collection(self.course, self.root.name, self.overrides, preview["revision"], check_new=True)
        self.assertEqual((self.root / "Лекции" / row["filename"]).read_bytes(), b"new")
        self.assertEqual(source.read_bytes(), b"new")
        self.assertEqual(mo.preview_saved_collection(self.course, self.root.name, {}, check_new=True)["added"], 0)


if __name__ == "__main__":
    unittest.main()
