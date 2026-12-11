"""Предпросмотр скачанных файлов и ручная проверка Moodle через локальный сервер."""
import base64
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlencode
from unittest.mock import patch
from zipfile import ZipFile

import _root
from pypdf import PdfWriter


class PreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        out = Path(tmp.name)
        os.environ["MOODLE_OFFLINE_DATA"] = str(out / "data")
        import gui

        cls.pdf = "ЛР 4.pdf"
        writer = PdfWriter()
        for _ in range(2):
            writer.add_blank_page(width=120, height=160)
        writer.write(out / cls.pdf)
        with ZipFile(out / "Конспект.docx", "w") as office:
            office.writestr("word/document.xml", '<w:document xmlns:w="urn:word"><w:body><w:p><w:r>'
                            '<w:t>&lt;script&gt;текст схемы&lt;/script&gt;</w:t></w:r></w:p></w:body></w:document>')
        (out / "Слайды.pptx").write_bytes(b"fake file for renderer")
        (out / "index.html").write_text("<p>Лекция</p>", encoding="utf-8")
        (out / "Старая страница.html").write_text(
            '<html><head><title>Страница</title></head><body><div class="mo-meta">Курс</div></body></html>',
            encoding="utf-8")
        (out / "Курс").mkdir()
        (out / "Курс" / "Задание.txt").write_text("Условие", encoding="utf-8")
        (out / "slide.css").write_text("p { color: black; }", encoding="utf-8")
        (out / "slide.woff").write_bytes(b"wOFF")
        cls.app = gui.APP = gui.App()
        cls.app.settings.update(out_dir=str(out), watch={"check": {"enabled": False}})
        server = ThreadingHTTPServer(("127.0.0.1", 0), gui.Handler)
        cls.port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)

    def request(self, path, method="GET", headers=None, data=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            body = json.dumps(data).encode() if data is not None else None
            conn.request(method, path, body=body, headers={"X-Token": self.app.token, **(headers or {})})
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def test_pdf_can_open_on_a_selected_page(self):
        query = urlencode({"path": self.pdf, "page": 2})
        code, headers, body = self.request("/api/pdf/page?" + query)
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(headers["X-PDF-Page"], "2")
        self.assertEqual(headers["X-PDF-Pages"], "2")
        self.assertTrue(body.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_android_pdf_preview_uses_system_renderer(self):
        import android

        png = b"\x89PNG\r\n\x1a\n"
        reply = "2:2:" + base64.b64encode(png).decode("ascii")
        query = urlencode({"path": self.pdf, "page": 2})
        with patch.object(android, "is_apk", return_value=True), patch.object(android, "_call", return_value=reply) as bridge:
            code, headers, body = self.request("/api/pdf/page?" + query)
        bridge.assert_called_once_with("renderPdfPage", str(Path(self.app.settings["out_dir"]) / self.pdf), 2, default="")
        self.assertEqual((code, headers["X-PDF-Page"], body), (200, "2", png))

    def test_pdf_thumbnail_uses_requested_page_and_small_bitmap(self):
        query = urlencode({"path": self.pdf, "page": 2, "thumb": 1})
        code, headers, body = self.request("/api/pdf/page?" + query)
        self.assertEqual((code, headers["X-PDF-Page"], headers["X-PDF-Pages"]), (200, "2", "2"))
        self.assertEqual(body[:8], b"\x89PNG\r\n\x1a\n")
        self.assertLessEqual(max(int.from_bytes(body[i:i + 4], "big") for i in (16, 20)), 221)

    def test_android_pdf_thumbnail_uses_small_renderer(self):
        import android

        png = b"\x89PNG\r\n\x1a\n"
        reply = "1:2:" + base64.b64encode(png).decode("ascii")
        query = urlencode({"path": self.pdf, "page": 1, "thumb": 1})
        with patch.object(android, "is_apk", return_value=True), patch.object(android, "_call", return_value=reply) as bridge:
            code, _, body = self.request("/api/pdf/page?" + query)
        bridge.assert_called_once_with("renderPdfThumbnail", str(Path(self.app.settings["out_dir"]) / self.pdf), 1, default="")
        self.assertEqual((code, body), (200, png))

    def test_office_preview_displays_text_in_sandbox(self):
        url = "/api/office/page?" + urlencode({"path": "Конспект.docx"})
        code, headers, body = self.request(url)
        self.assertEqual(code, 200)
        self.assertEqual(headers["X-Preview-Pages"], "1")
        self.assertTrue(headers["Content-Security-Policy"].startswith("sandbox; default-src 'none'"))
        self.assertNotIn(b"<script>", body)
        self.assertIn("&lt;script&gt;текст схемы&lt;/script&gt;".encode(), body)
        self.assertEqual(self.request(url, headers={"X-Token": "invalid"})[0], 403)

    def test_presentation_uses_powerpoint_export_when_available(self):
        import powerpoint_preview

        url = "/api/office/page?" + urlencode({"path": "Слайды.pptx", "page": 2})
        with patch.object(powerpoint_preview, "render", return_value=(b"\x89PNG\r\n\x1a\n", 2, 3)):
            code, headers, body = self.request(url)
        self.assertEqual((code, headers["X-Preview-Layout"], headers["X-Preview-Page"], headers["X-Preview-Pages"]),
                         (200, "powerpoint", "2", "3"))
        self.assertIn(b'data:image/png;base64,', body)
        with patch.object(powerpoint_preview, "render", return_value=None):
            self.assertEqual(self.request(url)[0], 422)

    def test_styles_and_fonts_work_in_the_sandbox(self):
        base = "/f/" + quote(self.app.token) + "/"
        origin = {"Origin": "null"}
        for name in ("slide.css", "slide.woff"):
            code, headers, _ = self.request(base + name, headers=origin)
            self.assertEqual(code, 200)
            self.assertEqual(headers["Access-Control-Allow-Origin"], "null")
        page = self.request(base + "index.html", headers=origin)
        self.assertNotIn("Access-Control-Allow-Origin", page[1])
        self.assertTrue(page[1]["Content-Security-Policy"].startswith("sandbox "))
        self.assertNotIn("allow-same-origin", page[1]["Content-Security-Policy"])

    def test_mobile_view_of_existing_saved_page_preserves_the_original_and_sandbox(self):
        base = "/f/" + quote(self.app.token) + "/"
        path = base + quote("Старая страница.html")
        plain = self.request(path)[2]
        code, headers, body = self.request(path + "?preview=1")
        self.assertEqual(code, 200)
        self.assertIn(b"overflow-wrap:anywhere", body)
        self.assertNotIn(b"allow-same-origin", headers["Content-Security-Policy"].encode())
        self.assertEqual(self.request(path)[2], plain)
        self.assertEqual(self.request(base + "index.html?preview=1")[2], "<p>Лекция</p>".encode())

    def test_local_folder_preview_highlights_the_file_and_cannot_escape_the_library(self):
        code, _, body = self.request("/api/folder", "POST", data={"path": "Курс/Задание.txt"})
        folder = json.loads(body)
        self.assertEqual(code, 200)
        self.assertTrue(folder["ok"])
        self.assertEqual(folder["selected"], "Задание.txt")
        self.assertEqual(folder["parent"], ".")
        self.assertEqual(folder["entries"], [{"name": "Задание.txt", "path": "Курс/Задание.txt", "dir": False}])
        self.assertEqual(self.request("/api/folder", "POST", data={"path": "../"})[0], 403)

    def test_manual_check_with_timer_off_and_deduplicates_an_in_flight_check(self):
        started, finished = threading.Event(), threading.Event()

        class Client:
            def probe(self):
                started.set()
                if not finished.wait(5):
                    raise TimeoutError()
                return "ok", 0.5

        self.app.new_client = Client
        path = "/api/moodle/check"
        with ThreadPoolExecutor() as executor:
            pending = executor.submit(self.request, path, "POST")
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(json.loads(self.request(path, "POST")[2]), {"ok": True, "checking": True})
            finally:
                finished.set()
            code, _, body = pending.result()
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["net"]["status"], "ok")
        self.assertEqual(self.app.net["latency"], 0.5)


if __name__ == "__main__":
    unittest.main()
