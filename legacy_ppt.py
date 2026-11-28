"""Чтение порядка слайдов, текста и растровых иллюстраций PowerPoint 97–2003 (MS-PPT, MS-ODRAW)."""
from __future__ import annotations

from struct import unpack_from

from olefile import OleFileIO

_SLIDE, _SLIDE_LIST, _SLIDE_PERSIST = 1006, 4080, 1011
_TEXT_CHARS, _TEXT_BYTES, _USER_EDIT, _PERSIST_DIRECTORY = 4000, 4008, 4085, 6002
_TEXTBOX, _PROPERTY_TABLE, _BLIP_ENTRY = 0xF00D, 0xF00B, 0xF007


def _record(data, offset, boundary=None):
    limit = len(data) if boundary is None else boundary
    if not 0 <= offset <= limit - 8:
        raise ValueError("Файл PowerPoint повреждён")
    options, kind, size = unpack_from("<HHI", data, offset)
    start = offset + 8
    end = start + size
    if end > limit:
        raise ValueError("Файл PowerPoint повреждён")
    return kind, options, start, end


def _children(data, start, end):
    while start < end:
        rec = _record(data, start, end)
        yield rec
        start = rec[3]


def _walk(data, start, end, depth=0):
    if depth > 40:
        raise ValueError("Слишком много вложенных объектов PowerPoint")
    for rec in _children(data, start, end):
        yield rec
        kind, options, begin, stop = rec
        if options & 15 == 15 or kind == _TEXTBOX:
            yield from _walk(data, begin, stop, depth + 1)


def _directory(data, edit):
    """Объекты текущей редакции файла; новые записи перекрывают старые."""
    seen, offsets = set(), {}
    document = None
    while edit not in seen:
        seen.add(edit)
        kind, _, start, end = _record(data, edit)
        if kind != _USER_EDIT or end - start < 28:
            raise ValueError("Не найдена текущая редакция PowerPoint")
        previous, directory, doc = unpack_from("<III", data, start + 8)
        if document is None:
            document = doc
        kind, _, pos, end = _record(data, directory)
        if kind != _PERSIST_DIRECTORY:
            raise ValueError("Не найден список объектов PowerPoint")
        while pos + 4 <= end:
            packed, = unpack_from("<I", data, pos)
            pos += 4
            first, count = packed & 0xFFFFF, packed >> 20
            if pos + 4 * count > end:
                raise ValueError("Список объектов PowerPoint повреждён")
            for i in range(count):
                offsets.setdefault(first + i, unpack_from("<I", data, pos)[0])
                pos += 4
        if previous == 0:
            break
        if previous >= edit:
            raise ValueError("Список редакций PowerPoint повреждён")
        edit = previous
    return offsets, offsets[document]


def _text(data, rec):
    kind, _, start, end = rec
    if kind == _TEXT_CHARS:
        return data[start:end].decode("utf-16-le", errors="replace").splitlines()
    if kind == _TEXT_BYTES:
        return data[start:end].decode("latin-1").splitlines()
    return ()


def _stream(ole, name, limit):
    if ole.get_size(name) > limit:
        raise ValueError("В презентации слишком большой раздел")
    return ole.openstream(name).read()


def read_page(path, number, max_image):
    with path.open("rb") as file, OleFileIO(file) as ole:
        current = _stream(ole, "Current User", 2**20)
        if len(current) < 20:
            raise ValueError("Файл PowerPoint повреждён")
        token, edit = unpack_from("<II", current, 12)
        if token != 0xE391C05F:
            raise ValueError("Презентация защищена паролем или имеет неподдерживаемый формат")
        data = _stream(ole, "PowerPoint Document", 32 * 2**20)
        offsets, document = _directory(data, edit)
        kind, _, start, end = _record(data, document)
        if kind != 1000:
            raise ValueError("Файл PowerPoint повреждён")
        outline = next((r for r in _children(data, start, end) if r[0] == _SLIDE_LIST and r[1] >> 4 == 0), None)
        if outline is None:
            raise ValueError("В презентации нет слайдов")
        slides = []
        for rec in _children(data, outline[2], outline[3]):
            kind, _, begin, stop = rec
            if kind == _SLIDE_PERSIST and stop - begin >= 4:
                slides.append((unpack_from("<I", data, begin)[0], []))
            elif slides:
                slides[-1][1].extend(_text(data, rec))
        if not slides:
            raise ValueError("В презентации нет слайдов")
        number = max(1, min(number, len(slides)))
        slide_id, lines = slides[number - 1]
        kind, _, sl_start, sl_end = _record(data, offsets[slide_id])
        if kind != _SLIDE:
            raise ValueError("Не удалось прочитать слайд PowerPoint")
        pictures = set()
        for rec in _walk(data, sl_start, sl_end):
            lines.extend(_text(data, rec))
            kind, opt, begin, stop = rec
            if kind == _PROPERTY_TABLE and begin + 6 * (opt >> 4) <= stop:
                for index in range(opt >> 4):
                    prop, value = unpack_from("<HI", data, begin + index * 6)
                    if prop & 0x3FFF == 260 and not prop & 0x8000:
                        pictures.add(value)
        images = []
        if pictures and ole.exists("Pictures"):
            media = _stream(ole, "Pictures", 32 * 2**20)
            entries = [r for r in _walk(data, start, end) if r[0] == _BLIP_ENTRY]
            remaining = 12 * 2**20
            for index in sorted(pictures):
                if not 0 < index <= len(entries) or remaining <= 0:
                    continue
                _, _, begin, stop = entries[index - 1]
                if stop - begin < 36:
                    continue
                offset, = unpack_from("<I", data, begin + 28)
                if offset >= len(media):
                    continue
                _, _, start_image, end_image = _record(media, offset)
                if end_image - start_image > min(max_image, remaining):
                    continue
                encoded = media[start_image:end_image]
                for signature in (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"):
                    mark = encoded.find(signature, 16, 48)
                    if mark >= 0:
                        content = encoded[mark:]
                        images.append(content)
                        remaining -= len(content)
                        break
    return list(dict.fromkeys(line.strip() for line in lines if line.strip())), images, number, len(slides)
