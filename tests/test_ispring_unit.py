"""Offline HTML5 lecture detection and static slide export."""
import tempfile
import unittest
from pathlib import Path

import _root
import ispring


class SpringTest(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.tmp)
        self.deck = self.root / "Лекция"
        self.data = self.deck / "res" / "data"
        self.data.mkdir(parents=True)
        self.player = self.data.parent / "index.html"
        self.player.write_text("<!-- Created with iSpring --><!-- 744 644 -->", encoding="utf-8")
        self.index = self.deck / "_оглавление.html"
        self.index.write_text('<a href="res/index.html">Открыть</a>', encoding="utf-8")

    def add_slide(self, number, text):
        stem = self.data / f"slide{number}"
        stem.with_suffix(".js").write_text("loadHandler(0, '" + text + "', '{}');", encoding="utf-8")
        stem.with_suffix(".css").write_text(".slide{clip:rect(0px,720px,540px,0px)}", encoding="utf-8")

    def test_export_keeps_number_order_and_selectable_text(self):
        self.add_slide(10, "<div>Последний слайд</div>")
        self.add_slide(2, r'<div>Формула: Я \u03b1</div><img src="data/image.png">')
        (self.data / "image.png").write_bytes(b"mock image")
        lecture = ispring.detect(self.index, self.root)
        self.assertEqual((lecture.width, lecture.height), (744, 644))
        result = ispring.printable(lecture).decode()
        self.assertIn("size:720px 540px", result)
        self.assertIn("data:image/png;base64,", result)
        self.assertLess(result.index("Формула: Я α"), result.index("Последний слайд"))

    def test_export_does_not_execute_scripts_or_include_other_files(self):
        (self.deck / "outside.png").write_bytes(b"outside")
        self.add_slide(1, '<div onclick="bad()">Текст<img src="../../outside.png"><script>bad()</script></div>')
        result = ispring.printable(ispring.detect(self.player, self.root)).decode()
        self.assertNotIn("outside.png", result)
        self.assertNotIn("bad()", result)
        self.assertIsNone(ispring.detect(self.player, self.root / "elsewhere"))


if __name__ == "__main__":
    unittest.main()
