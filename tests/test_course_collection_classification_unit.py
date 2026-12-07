import json
import tempfile
import unittest
from pathlib import Path

import _root  # noqa: F401
import moodle_offline as mo


class CollectionClassificationTest(unittest.TestCase):
    def test_owner_and_web_classification(self):
        examples = [
            ("Белов Андрей", "МЛТА_ЛЗ-ПЗ№1_Белов_А_П.pdf_compressed.pdf", mo.COLLECTION_REPORTS),
            ("Андрей Петрович Белов", "МЛТА_ПЗ№2_Белов А.П. (1).pdf", mo.COLLECTION_REPORTS),
            ("Семён Сергеевич Ёлкин", "Отчёт С.С. Елкин.docx", mo.COLLECTION_REPORTS),
            ("Анна Белова", "ПЗ-1 Белов_А_А.pdf", None),
            ("Андрей Белов", "ПЗ-1 Белова.pdf", None),
            ("Андрей Белов", "ПЗ-1 Белов_В_А.pdf", None),
            ("Андрей Белов", "Лекция Белов А.П.pdf", None),
            ("", "ПЗ_1_Основы теории графов.pdf", None),
            ("Андрей Белов", "Практическая-лабораторная работа №1-2.HTML", mo.COLLECTION_WEB),
        ]
        for user, filename, expected in examples:
            with self.subTest(user=user, filename=filename):
                owner = mo._collection_owner_pattern(user)
                self.assertEqual(mo._collection_special_kind(filename, owner), expected)
        self.assertEqual(mo._collection_special_kind("index.htm", None, submission=True), mo.COLLECTION_REPORTS)

    def test_reclassify_saved_collection_only_when_requested(self):
        with tempfile.TemporaryDirectory() as temp:
            course = Path(temp).resolve()
            report = "ПЗ-1_Белов_А_П.pdf"
            page = "Практическая-лабораторная работа №1.html"
            for name in (report, page):
                (course / name).write_bytes(b"content")
            data = {"sections": [{"number": 1, "name": "Неделя", "items": [
                {"name": "Задание", "kind": "ПЗ", "files": [{"path": report}, {"path": page}]},
            ]}]}
            (course / ".course.json").write_text(json.dumps(data), encoding="utf-8")
            draft = mo.preview_course_collection(course, user_name="Андрей Белов")
            self.assertEqual(draft["counts"], {mo.COLLECTION_REPORTS: 1, mo.COLLECTION_WEB: 1})
            overrides = {row["key"]: "ПЗ" for rows in draft["folders"].values() for row in rows}
            saved = mo.export_course_collection(course, overrides=overrides, user_name="Андрей Белов")["path"]
            unchanged = mo.preview_saved_collection(course, saved.name, {}, user_name="Андрей Белов")
            self.assertEqual(unchanged["counts"], {"ПЗ": 2})

            options = {"user_name": "Андрей Белов", "check_categories": True}
            preview = mo.preview_saved_collection(course, saved.name, {}, **options)
            self.assertEqual(preview["recategorized"], 2)
            self.assertEqual(len(list((saved / "ПЗ").iterdir())), 2)
            report_key = preview["folders"][mo.COLLECTION_REPORTS][0]["key"]
            overrides = {report_key: "ПЗ"}
            preview = mo.preview_saved_collection(course, saved.name, overrides, **options)
            self.assertEqual(preview["recategorized"], 1)
            mo.edit_saved_collection(course, saved.name, overrides, preview["revision"], **options)
            self.assertEqual(len(list((saved / "ПЗ").iterdir())), 1)
            self.assertEqual(len(list((saved / mo.COLLECTION_WEB).iterdir())), 1)
            self.assertTrue((course / page).is_file())


if __name__ == "__main__":
    unittest.main()
