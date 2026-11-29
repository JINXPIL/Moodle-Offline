"""Локальный предпросмотр учебных документов: текст, таблицы и изображения, без исполнения содержимого."""
from __future__ import annotations

import base64
import csv
import io
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from html import escape
from pathlib import Path

import search
import xlsx_schedule

FORMATS = frozenset({".ppt", ".pptx", ".docx", ".xlsx", ".odt", ".odp", ".ods", ".csv", ".tsv"})
MAX_FILE = 64 * 2**20
MAX_XML = 12 * 2**20
MAX_IMAGE = 6 * 2**20
MAX_ROWS, MAX_COLS = 300, 40


def _xml(package, name):
    if package.getinfo(name).file_size > MAX_XML:
        raise ValueError("В документе слишком большой раздел")
    with package.open(name) as stream:
        return ET.parse(stream).getroot()


def _target(part, reference):
    if not reference or ":" in reference or "\\" in reference or reference.startswith("//"):
        return ""
    return posixpath.normpath(reference.lstrip("/") if reference.startswith("/") else
                              posixpath.join(posixpath.dirname(part), reference))


def _relations(package, part):
    folder, name = posixpath.split(part)
    rels = posixpath.join(folder, "_rels", name + ".rels")
    if rels not in package.namelist():
        return {}
    return {r.get("Id"): (r.get("Type", ""), _target(part, r.get("Target", "")))
            for r in _xml(package, rels) if r.get("TargetMode") != "External"}


def _image(data):
    fmt = next((kind for prefix, kind in ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"),
                                         (b"GIF87a", "gif"), (b"GIF89a", "gif"), (b"BM", "bmp"))
                if data.startswith(prefix)), "")
    return f'<img alt="Иллюстрация" src="data:image/{fmt};base64,{base64.b64encode(data).decode("ascii")}">' if fmt else ""


class Images:
    def __init__(self, package):
        self.package = package
        self.remaining = 12 * 2**20

    def embed(self, part):
        if not part or part not in self.package.namelist():
            return ""
        size = self.package.getinfo(part).file_size
        if size > min(self.remaining, MAX_IMAGE):
            return ""
        self.remaining -= size
        return _image(self.package.read(part))


def _text_lines(lines):
    return "".join(f"<p>{escape(line)}</p>" for line in lines if line.strip())


def _table(rows, truncated=False):
    body = "".join("<tr>" + "".join(f"<td>{escape(cell[:1000])}</td>" for cell in row[:MAX_COLS]) + "</tr>"
                   for row in rows[:MAX_ROWS])
    note = '<p class="muted">Показана начальная часть таблицы.</p>' if truncated else ""
    return '<div class="scroll"><table>' + body + '</table></div>' + note if body else ""


def _page(number, total):
    if total < 1:
        raise ValueError("В документе нет страниц для просмотра")
    return min(total, max(1, number))


def _position(element):
    if element is None:
        return None
    off, ext = element.find("{*}off"), element.find("{*}ext")
    if off is None or ext is None:
        return None
    return tuple(int(v) for v in (off.get("x", 0), off.get("y", 0), ext.get("cx", 0), ext.get("cy", 0)))


def _shape_box(shape):
    transform = shape.find("{*}spPr/{*}xfrm")
    return _position(transform if transform is not None else shape.find("{*}xfrm"))


def _placeholder(shape):
    element = next(search._iter(shape, "ph"), None)
    return (element.get("idx", "0"), element.get("type", "")) if element is not None else None


def _pptx(package, number):
    part = "ppt/presentation.xml"
    presentation = _xml(package, part)
    relations = _relations(package, part)
    slides = [relations.get(el.get(f"{{{search.R_NS}}}id"), ("", ""))[1] for el in search._iter(presentation, "sldId")]
    slides = [name for name in slides if name in package.namelist()]
    number = _page(number, len(slides))
    slide = slides[number - 1]
    rels = _relations(package, slide)
    size = presentation.find("{*}sldSz")
    width = max(1, int(size.get("cx"))) if size is not None else 9144000
    height = max(1, int(size.get("cy"))) if size is not None else 6858000
    layouts = next((path for kind, path in rels.values() if kind.endswith("/slideLayout")), "")
    template = {}
    if layouts in package.namelist():
        for shape in search._iter(_xml(package, layouts), "sp"):
            key, box = _placeholder(shape), _shape_box(shape)
            if key and box:
                template[key] = box
                template.setdefault((key[0], ""), box)
    images = Images(package)
    content, extra, outline = [], [], []
    tree = _xml(package, slide).find("{*}cSld/{*}spTree")
    for shape in tree if tree is not None else ():
        kind = search._ln(shape.tag)
        if kind not in ("sp", "pic", "graphicFrame", "grpSp"):
            continue
        image = "".join(images.embed(rels.get(picture.get(f"{{{search.R_NS}}}embed"), ("", ""))[1])
                        for picture in search._iter(shape, "blip"))
        lines = search._a_paragraphs(shape)
        if not lines and not image:
            continue
        html = image + _text_lines(lines)
        key = _placeholder(shape)
        box = _shape_box(shape) or (template.get(key) or template.get((key[0], "")) if key else None)
        if box and box[2] > 0 and box[3] > 0 and kind != "grpSp":
            x, y, w, h = box
            props = next((p for p in search._iter(shape, "rPr") if p.get("sz")), None)
            point_size = int(props.get("sz")) / 100 if props is not None else (28 if key and key[1] in ("title", "ctrTitle") else 18)
            font = max(.8, min(16, point_size * 12700 / width * 100))
            style = f'left:{x/width:.6%};top:{y/height:.6%};width:{w/width:.6%};min-height:{h/height:.6%};font-size:{font:.3f}cqw'
            content.append(f'<div class="shape{" picture" if image and not lines else ""}" style="{style}">{html}</div>')
            outline.extend(lines)
        else:
            extra.append(html)
    page = (f'<div class="slide" style="aspect-ratio:{width}/{height};--slide-ratio:{width/height:.6f}">'
            + "".join(content) + "</div>") if content else ""
    readable = "<details><summary>Текст слайда</summary>" + _text_lines(outline) + "</details>" if outline else ""
    return page + "".join(extra) + readable, number, len(slides)


def _docx(package):
    part = "word/document.xml"
    rels = _relations(package, part)
    images = Images(package)
    root = _xml(package, part).find("{*}body")
    if root is None:
        raise ValueError("В документе нет основного текста")

    def paragraph(node):
        chunks = []
        for child in node.iter():
            tag = search._ln(child.tag)
            if tag == "t":
                chunks.append(escape(child.text or ""))
            elif tag in ("br", "cr"):
                chunks.append("<br>")
            elif tag == "tab":
                chunks.append(" ")
            elif tag == "blip":
                rid = child.get(f"{{{search.R_NS}}}embed")
                chunks.append(images.embed(rels.get(rid, ("", ""))[1]))
        prop = node.find("{*}pPr/{*}pStyle")
        style = next(iter(prop.attrib.values()), "") if prop is not None else ""
        tag = "h2" if style in ("Title", "Heading1", "Heading2") else "p"
        return f'<{tag}>' + "".join(chunks) + f'</{tag}>'

    parts = []
    for node in root:
        tag = search._ln(node.tag)
        if tag == "p":
            parts.append(paragraph(node))
        elif tag == "tbl":
            rows = [[" ".join("".join(t.text or "" for t in search._iter(p, "t")) for p in search._iter(cell, "p"))
                     for cell in row.findall("{*}tc")] for row in node.findall("{*}tr")]
            parts.append(_table(rows, len(rows) > MAX_ROWS or any(len(row) > MAX_COLS for row in rows)))
    return "".join(parts), 1, 1


def _xlsx(package, number):
    part = "xl/workbook.xml"
    rels = _relations(package, part)
    sheets = [(el.get("name", ""), rels.get(el.get(f"{{{search.R_NS}}}id"), ("", ""))[1])
              for el in search._iter(_xml(package, part), "sheet")]
    sheets = [(title, path) for title, path in sheets if path in package.namelist()]
    number = _page(number, len(sheets))
    title, sheet_path = sheets[number - 1]
    shared_path = "xl/sharedStrings.xml"
    shared = [xlsx_schedule._text_of(si) for si in _xml(package, shared_path)] if shared_path in package.namelist() else []
    if package.getinfo(sheet_path).file_size > MAX_XML:
        raise ValueError("Лист слишком большой для просмотра")
    sheet = xlsx_schedule._read_sheet(title, package.read(sheet_path), shared)
    rows, cols = min(sheet.max_row, MAX_ROWS), min(sheet.max_col, MAX_COLS)
    data = [[sheet.get(r, c) for c in range(1, cols + 1)] for r in range(1, rows + 1)]
    return f"<h2>{escape(title)}</h2>" + _table(data, sheet.max_row > rows or sheet.max_col > cols), number, len(sheets)


def _odf(package, number, ext):
    root = _xml(package, "content.xml")
    if ext == ".odt":
        pages = [root]
    else:
        tag = f"{{{search.ODF_DRAW}}}page" if ext == ".odp" else f"{{{search.ODF_TABLE}}}table"
        pages = list(root.iter(tag))
    number = _page(number, len(pages))
    node = pages[number - 1]
    if ext == ".ods":
        rows = []
        cut = False
        for row in search._iter(node, "table-row"):
            cells = []
            for cell in row:
                value = "\n".join(search._odf_para(p) for p in search._iter(cell, "p"))
                value = value or cell.get(f"{{{search.ODF_OFFICE}}}value", "")
                repeat = int(cell.get(f"{{{search.ODF_TABLE}}}number-columns-repeated", "1"))
                cells.extend([value] * min(max(0, repeat), MAX_COLS - len(cells)))
                if len(cells) >= MAX_COLS:
                    cut = True
                    break
            repeat = int(row.get(f"{{{search.ODF_TABLE}}}number-rows-repeated", "1"))
            rows.extend([cells] * min(max(0, repeat), MAX_ROWS - len(rows)))
            if len(rows) >= MAX_ROWS:
                cut = True
                break
        title = node.get(f"{{{search.ODF_TABLE}}}name", "")
        html = f"<h2>{escape(title)}</h2>" + _table(rows, cut)
    else:
        images = Images(package)
        html = _text_lines(search._odf_para(el) for el in node.iter() if search._ln(el.tag) in ("p", "h"))
        html += "".join(images.embed(_target("content.xml", el.get("{http://www.w3.org/1999/xlink}href", "")))
                        for el in search._iter(node, "image"))
    return html, number, len(pages)


def _csv(path):
    with path.open("rb") as stream:
        data = stream.read(2**20 + 1)
    truncated = len(data) > 2**20
    if truncated:
        data = data[:2**20].rsplit(b"\n", 1)[0]
    try:
        text = data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1251", errors="replace")
    if path.suffix.lower() == ".tsv":
        delimiter = "\t"
    else:
        try:
            delimiter = csv.Sniffer().sniff(text[:8192], delimiters=",;\t").delimiter
        except csv.Error:
            delimiter = ","
    rows = []
    for row in csv.reader(io.StringIO(text), delimiter=delimiter):
        if len(rows) == MAX_ROWS:
            truncated = True
            break
        truncated |= len(row) > MAX_COLS
        rows.append(row[:MAX_COLS])
    return _table(rows, truncated), 1, 1


def render(path: Path, number: int) -> tuple[str, int, int]:
    ext = path.suffix.lower()
    if ext not in FORMATS:
        raise ValueError("Этот формат нельзя посмотреть внутри программы")
    if path.stat().st_size > MAX_FILE:
        raise ValueError("Файл слишком большой для встроенного просмотра")
    try:
        if ext in (".csv", ".tsv"):
            html, page, total = _csv(path)
        elif ext == ".ppt":
            import legacy_ppt
            lines, pictures, page, total = legacy_ppt.read_page(path, number, MAX_IMAGE)
            html = _text_lines(lines) + "".join(_image(picture) for picture in pictures)
        else:
            with zipfile.ZipFile(path) as package:
                if ext == ".pptx":
                    html, page, total = _pptx(package, number)
                elif ext == ".docx":
                    html, page, total = _docx(package)
                elif ext == ".xlsx":
                    html, page, total = _xlsx(package, number)
                else:
                    html, page, total = _odf(package, number, ext)
    except (zipfile.BadZipFile, ET.ParseError, KeyError, csv.Error, RuntimeError, OSError) as e:
        raise ValueError("Не удалось прочитать документ. Возможно, он повреждён или защищён паролем.") from e
    body = html or '<p class="muted">Здесь нет содержимого, доступного для просмотра.</p>'
    return _HTML + body + "</main></body></html>", page, total


def native_slide(png: bytes) -> str:
    return _HTML + f'<div class="native-slide">{_image(png)}</div></main></body></html>'


_HTML = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
<style>
*{box-sizing:border-box} body{margin:0;padding:12px;color:#252a32;background:#fff;font:16px/1.5 system-ui,sans-serif}
main{max-width:950px;margin:auto;overflow-wrap:anywhere} p{margin:.4em 0} h2{font-size:1.25em;margin:.35em 0}
img{max-width:100%;height:auto} .muted{color:#59616d} .scroll{overflow:auto}
table{border-collapse:collapse;margin:.6em 0} td{border:1px solid #cdd2d9;padding:.35em .55em;white-space:pre-wrap;min-width:1.8em}
.slide{position:relative;container-type:inline-size;overflow:hidden;background:#fff;border:1px solid #cdd2d9;margin:0 auto .8em;
width:min(100%,calc((100vh - 24px) * var(--slide-ratio)))}
.native-slide img{display:block;width:auto;max-width:100%;max-height:calc(100vh - 24px);margin:auto;object-fit:contain}
.shape{position:absolute;line-height:1.16;font-size:1em} .shape p{margin:0 0 .18em} .picture img{width:100%;height:100%;object-fit:fill}
</style></head><body><main>"""
