"""Static export of saved iSpring HTML5 slides, without running the package's scripts."""
import base64
import hashlib
import html
import mimetypes
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from bs4 import BeautifulSoup

import moodle_offline as mo


_SLIDE = re.compile(r"""loadHandler\(\s*(\d+)\s*,\s*(['"])((?:\\[\s\S]|(?!\2)[^\\])*)\2""")
_ESCAPE = re.compile(r"""\\(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|(.))""")
_URL = re.compile(r"""url\(\s*['"]?([^'")]+?)['"]?\s*\)""", re.I)
_SIZE = re.compile(r"<!--\s*(\d{2,4})\s+(\d{2,4})\s*-->")
_CLIP = re.compile(r"clip:\s*rect\(\s*0px\s*,\s*(\d+)px\s*,\s*(\d+)px\s*,\s*0px", re.I)
_MEDIA = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".woff", ".woff2", ".ttf", ".otf"}
_TAGS = {"div", "span", "p", "br", "img", "b", "i", "em", "strong", "sub", "sup", "a",
         "table", "tbody", "tr", "td", "ul", "ol", "li"}


def _read(path, limit):
    with mo.fopen(path) as f:
        return f.read(limit + 1)


@dataclass(frozen=True)
class Lecture:
    player: Path
    width: int
    height: int

    @property
    def data(self):
        return self.player.parent / "data"


def detect(path, root):
    if path.suffix.lower() not in (".html", ".htm"):
        return None
    root = root.resolve()
    entry = path.resolve()
    if not entry.is_relative_to(root):
        return None
    try:
        head = _read(entry, 16384).decode("utf-8", errors="replace")
        if "Created with iSpring" not in head:
            links = BeautifulSoup(head, "html.parser").find_all("a", href=True)
            if not any(a["href"] == "res/index.html" for a in links):
                return None
            entry = (path.parent / "res" / "index.html").resolve()
            if not entry.is_relative_to(root):
                return None
            head = _read(entry, 4096).decode("utf-8", errors="replace")
        if "Created with iSpring" not in head:
            return None
        size = _SIZE.search(head)
        width, height = map(int, size.groups()) if size else (744, 644)
        return Lecture(entry, width, height)
    except OSError:
        return None


def _unescape(match):
    code = match[1] or match[2]
    if code:
        return chr(int(code, 16))
    return {"n": "\n", "r": "\r", "t": "\t"}.get(match[3], match[3])


def printable(lecture, *, print_button=False):
    """Create a self-contained document with one slide per printed page."""
    data = lecture.data
    if data.resolve() != data or not data.is_dir():
        raise ValueError("Не найдены файлы слайдов iSpring.")
    slides = sorted((int(m[1]), p) for p in data.glob("slide*.js")
                    if (m := re.fullmatch(r"slide(\d+)\.js", p.name)))
    if not slides or len(slides) > 300:
        raise ValueError("Не удалось найти набор слайдов для экспорта.")

    assets = {}
    size = 0

    def asset(src):
        nonlocal size
        name = unquote(src.strip()).removeprefix("./").removeprefix("data/")
        p = data / name
        if p.parent != data or p.suffix.lower() not in _MEDIA or p.resolve() != p:
            return ""
        if name not in assets:
            try:
                raw = _read(p, 12 << 20)
            except OSError:
                return ""
            size += len(raw)
            if len(raw) > 12 << 20 or size > 60 << 20:
                raise ValueError("Слишком много данных для экспорта лекции.")
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            assets[name] = f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"
        return assets[name]

    def css_urls(css):
        return _URL.sub(lambda m: f'url("{asset(m[1])}")', css)

    pages = []
    total = 0
    for index, script in slides:
        css_path = script.with_suffix(".css")
        if script.resolve() != script or css_path.resolve() != css_path:
            raise ValueError("Не удалось прочитать слайд.")
        raw = _read(script, 3 << 20)
        css_raw = _read(css_path, 1 << 20)
        if len(raw) > 3 << 20 or len(css_raw) > 1 << 20:
            raise ValueError("Слайд слишком большой для экспорта.")
        js = raw.decode("utf-8-sig", errors="replace")
        css = css_raw.decode("utf-8-sig", errors="replace")
        match = _SLIDE.search(js)
        if not match:
            raise ValueError(f"Не удалось разобрать слайд {index}.")
        markup = re.sub(r"\\(?:\r\n|\n|\r)", "", match[3])
        fragment = BeautifulSoup(_ESCAPE.sub(_unescape, markup), "html.parser")
        for tag in list(fragment.find_all(True)):
            if not tag.name:
                continue
            if tag.name not in _TAGS:
                tag.decompose()
                continue
            tag.attrs = {k: v for k, v in tag.attrs.items()
                         if k in {"id", "class", "style", "src", "alt", "width", "height"}}
            if tag.get("src"):
                tag["src"] = asset(tag["src"])
            if tag.get("style"):
                tag["style"] = css_urls(tag["style"])
        markup, sheet = str(fragment), css_urls(css)
        total += len(markup.encode("utf-8", errors="replace")) + len(sheet.encode("utf-8"))
        if total > 80 << 20:
            raise ValueError("Лекция слишком большая для экспорта.")
        pages.append((markup, sheet, _CLIP.search(css)))

    dimensions = next((m.groups() for _, _, m in pages if m), (lecture.width, lecture.height))
    width, height = map(int, dimensions)
    if not (1 <= width <= 10000 and 1 <= height <= 10000):
        raise ValueError("Некорректный размер слайдов.")
    fonts = []
    for p in sorted(data.glob("fnt*")):
        if re.fullmatch(r"fnt\d+\.(?:woff2?|ttf|otf)", p.name, re.I) and (src := asset(p.name)):
            fonts.append(f'@font-face{{font-family:{p.stem};src:url("{src}");font-weight:100 900;font-style:normal}}')
    css = "".join(fonts) + "".join(sheet for _, sheet, _ in pages)
    css = re.sub(r"</style", "", css, flags=re.I)
    title = html.escape(lecture.player.parent.parent.name)
    body = "".join(f'<section class="mo-slide">{markup}</section>' for markup, _, _ in pages)
    script_policy = ""
    if print_button:
        script = 'document.getElementById("mo-print").addEventListener("click", () => window.print());'
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        script_policy = f"; script-src 'sha256-{digest}'"
        body = ('<header class="mo-print-bar"><button id="mo-print">Печать / Сохранить в PDF</button>'
                '<span>В окне печати выберите «Сохранить в PDF».</span></header>'
                + body + f"<script>{script}</script>")
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; form-action 'none'{script_policy}">
<title>{title}</title><style>
@page {{size:{width}px {height}px;margin:0}}
body{{margin:0;background:#e6e8eb}} .mo-slide{{position:relative;width:{width}px;height:{height}px;overflow:hidden;background:white;margin:0 auto 12px;break-after:page;print-color-adjust:exact;-webkit-print-color-adjust:exact}}
.mo-slide:last-child{{break-after:auto}} .mo-slide *{{position:absolute;transform-origin:0 0}}
.mo-slide .slide{{white-space:nowrap;font-size:0}} .mo-slide .relpos{{position:relative!important;vertical-align:top}}
.mo-print-bar{{position:sticky;top:0;z-index:1;display:flex;gap:12px;flex-wrap:wrap;align-items:center;padding:12px;background:#fff;font:14px system-ui,sans-serif}}
.mo-print-bar button{{padding:8px 12px;cursor:pointer}}
@media print{{.mo-slide{{margin:0}}.mo-print-bar{{display:none}}}} {css}
</style></head><body>{body}</body></html>""".encode("utf-8", errors="replace")
