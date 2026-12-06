# -*- coding: utf-8 -*-
"""
Расписание СевГУ для офлайна (часть Moodle Offline).

Источники:
  • ysturasp.ru — зеркало расписания СевГУ, открывается по неделям (?week=N) → можно сохранить любой период;
  • schedule.sevsu.ru и timetable.sevsu.ru — официальные сайты; их страницы открываются через Edge/Chrome
    в фоне (как в обычном браузере), сохраняются снимками «как на сайте» (HTML + PDF) и разбираются на пары.

Результат — папка «Расписание» в папке сохранения:
  index.html       — офлайн-расписание: неделя / месяц / список, фильтр подгрупп и типов, «сейчас идёт»;
  raspisanie.ics   — календарь для телефона / Google / Outlook;
  снимки/…         — исходные страницы сайтов;  data/…json — данные по источникам (копятся между запусками).
"""
from __future__ import annotations

import hashlib
import html as htmllib
import json
import os
import random
import re
import subprocess
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlencode, urljoin, urlparse, urlunparse
from uuid import uuid4

from bs4 import BeautifulSoup

import moodle_offline as mo
import electives as el
import xlsx_schedule as xs

SCHEDULE_DIR = "Расписание"
OTHER_DIR = "Другие группы"           # Расписание/Другие группы/<код группы>/ — чужие расписания (см. sch_book.py)
IMPORT_SRC = "imported"               # «источник» для пар, пришедших из файла другого человека (data/imported.json)
SESSION_EXCEL_SRC = "excel_session"
DEFAULT_GROUP = "ib-b-25-2-o"          # ТОЛЬКО пример страницы группы, откуда сайт отдаёт список отделов. Своей группой пользователя
                                       # не подставлять: раньше у каждого нового пользователя «своей» оказывалась группа автора (1.27.0)
MSK = timezone(timedelta(hours=3))   # Севастополь/Москва: UTC+3 без перехода на летнее время

SOURCES = {
    "schedule": {
        "title": "schedule.sevsu.ru — официальное расписание группы (все потоки и подгруппы)",
        "short": "Группа (официальное)",
        "url": "https://schedule.sevsu.ru/groups/{group}",
        "site": "https://schedule.sevsu.ru/groups/{group}",
    },
    "timetable": {
        "title": "timetable.sevsu.ru — личное расписание студента (нужен вход СевГУ)",
        "short": "Личное (после входа)",
        "url": "https://timetable.sevsu.ru/timetablestudent",
        "site": "https://timetable.sevsu.ru/timetablestudent",
        "auth": True,
    },
    "ysturasp": {
        "title": "ysturasp.ru — зеркало расписания СевГУ (запасной источник)",
        "short": "Зеркало ysturasp",
        "url": "https://ysturasp.ru/schedule/sevsu?group={group}&week={week}",
        "current": "https://ysturasp.ru/schedule/sevsu?group={group}",
        "site": "https://ysturasp.ru/schedule/sevsu?group={group}",
    },
    "excel": {
        "title": "sevsu.ru/univers/shedule — Excel-таблица расписания на весь семестр (от университета)",
        "short": "Excel (семестр)",
        "url": "https://www.sevsu.ru/univers/shedule/",
        "site": "https://www.sevsu.ru/univers/shedule/",
    },
}
AUTO_RANGES = ("2weeks", "month", "semester", "session")
SOURCE_ORDER = ["schedule", "timetable", "ysturasp", "excel"]      # порядок важен: при совпадении пар главнее первый
DEFAULT_SOURCES = ["schedule", "timetable"]


SOURCE_SETTINGS = ("schedule_sources", "schedule_urls", "schedule_source_names",
                   "schedule_removed_sources", "schedule_custom_sources")


def source_catalog(settings=None):
    settings = settings or {}
    removed = settings.get("schedule_removed_sources") or []
    urls = settings.get("schedule_urls") or {}
    names = settings.get("schedule_source_names") or {}
    catalog = {}
    for key, source in SOURCES.items():
        if key not in removed:
            title = names.get(key)
            catalog[key] = {**source, "url": urls.get(key) or source["url"]}
            if title:
                catalog[key].update(title=title, short=title)
            if urls.get(key) and urls[key] != source["url"]:
                catalog[key]["site"] = urls[key]
    for key, source in (settings.get("schedule_custom_sources") or {}).items():
        if re.fullmatch(r"custom_[a-f0-9]{32}", key) and isinstance(source, dict) and source.get("url") and source.get("name"):
            catalog[key] = {"title": source["name"], "short": source["name"], "url": source["url"], "site": source["url"]}
    return catalog


def selected_sources(settings, catalog=None):
    catalog = source_catalog(settings) if catalog is None else catalog
    requested = settings.get("schedule_sources")
    return [key for key in catalog if key in (requested if isinstance(requested, list) else DEFAULT_SOURCES)]


def change_source_settings(settings, action, key="", name="", url=""):
    catalog = source_catalog(settings)
    if action == "reset":
        for k in SOURCE_SETTINGS:
            settings.pop(k, None)
        return
    if action not in ("save", "delete") or (key and key not in catalog) or (action == "delete" and not key):
        raise ValueError("Источник не найден")
    selected = selected_sources(settings, catalog)
    custom = dict(settings.get("schedule_custom_sources") or {})
    if action == "delete":
        if key in SOURCES:
            settings["schedule_removed_sources"] = list(dict.fromkeys([*(settings.get("schedule_removed_sources") or []), key]))
        else:
            custom.pop(key)
        selected = [k for k in selected if k != key]
    else:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            raise ValueError("Укажите название источника до 100 символов")
        if not isinstance(url, str) or not url.strip() or len(url.strip()) > 2048:
            raise ValueError("Укажите корректный адрес HTTP или HTTPS")
        name, url = name.strip(), url.strip()
        try:
            parsed = urlparse(url)
            valid = (parsed.scheme in ("http", "https") and bool(parsed.hostname) and parsed.port != 0
                     and not parsed.username and not parsed.password and not re.search(r"[\s\\{}]", parsed.netloc)
                     and not re.search(r"[\s\\{}]", re.sub(r"\{(?:group|week|date|monday)\}", "", url)))
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Укажите адрес HTTP или HTTPS с допустимыми шаблонами")
        if key == "timetable" and (parsed.scheme != "https" or parsed.hostname != "timetable.sevsu.ru"
                                   or parsed.port not in (None, 443)):
            raise ValueError("Для личного расписания нужен защищённый адрес timetable.sevsu.ru")
        if key == "excel" and not is_sevsu_url(url):
            raise ValueError("Для таблицы университета нужен защищённый адрес sevsu.ru")
        if key in SOURCES:
            settings["schedule_urls"] = {**(settings.get("schedule_urls") or {}), key: url}
            settings["schedule_source_names"] = {**(settings.get("schedule_source_names") or {}), key: name}
        else:
            if not key:
                key = "custom_" + uuid4().hex
                selected.append(key)
            custom[key] = {"name": name, "url": url}
    settings["schedule_sources"] = selected
    settings["schedule_custom_sources"] = custom


def source_sites(group: str, catalog=None) -> dict:
    slug = group_slug(group)
    mon = monday(date.today())
    week = (mon - academic_week1()).days // 7 + 1
    return {key: (expand_source_url(source["site"], slug, week, mon)
                  if slug or "{group}" not in source["site"] else "")
            for key, source in (SOURCES if catalog is None else catalog).items()}


def expand_source_url(url, group, week, mon):
    return (url.replace("{group}", group).replace("{week}", str(week) if week is not None else "")
            .replace("{date}", mon.isoformat()).replace("{monday}", mon.isoformat()))

# Официальный сайт schedule.sevsu.ru сам берёт данные JSON-ом по неделям (/api/schedule) — читаем так же:
# быстро, точно и любую неделю семестра. Значения — из кода сайта (типы занятий, звонки).
SEVSU_BASE = "https://schedule.sevsu.ru"
SEVSU_API_V = "6.2"
FRESH_SCHEDULE = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
SEVSU_TYPES = ["Лекция", "Лабораторная (ЛЗ)", "Практика (ПЗ)", "Зачёт", "Дифференцированный зачёт",
               "Консультация перед экзаменом", "Экзамен", "ВУД"]
BELLS = {1: ("08:30", "10:00"), 2: ("10:10", "11:40"), 3: ("11:50", "13:20"), 4: ("14:00", "15:30"),
         5: ("15:40", "17:10"), 6: ("17:20", "18:50"), 7: ("19:00", "20:30"), 8: ("20:40", "22:10")}
PDF_WEEKS_MAX = 6          # снимков «как на сайте» (PDF) — не больше стольких недель за раз: дальше хватает офлайн-страницы

_TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                     ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "j", "k", "l", "m", "n", "o", "p", "r", "s", "t",
                      "u", "f", "h", "c", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya"]))


def group_slug(group: str) -> str:
    """«ИБ/б-25-2-о» → «ib-b-25-2-o» (как в адресе сайта); код из адреса возвращается как есть."""
    g = (group or "").strip().lower()
    if re.fullmatch(r"[a-z0-9\-]+", g):
        return g
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9]+", "-", "".join(_TRANSLIT.get(ch, ch) for ch in g))).strip("-")


GROUPS_CACHE = mo.DATA_DIR / "sevsu_groups.json"   # список отделов и групп schedule.sevsu.ru (для выбора и офлайна)


def load_groups_cache() -> dict:
    try:
        with mo.fopen(GROUPS_CACHE, "r", encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("groups", {})
        return d
    except (OSError, ValueError):
        return {"departments": [], "groups": {}, "current": ""}


def save_groups_cache(d: dict):
    try:
        mo.fmkdir(GROUPS_CACHE.parent)
        mo.write_text_atomic(GROUPS_CACHE, json.dumps(d, ensure_ascii=False))
    except OSError:
        pass


def _norm_group(g: str) -> str:
    return re.sub(r"[\s/_\-]+", "", (g or "").lower()).replace("ё", "е")


def resolve_group(text: str) -> str:
    """Группа как угодно: «ИБ/б-25-2-о», «иб/б-25-2о», «ib-b-25-2-o» → код из адреса сайта (по списку СевГУ, если он есть)."""
    t = (text or "").strip()
    n = _norm_group(t)
    for gs in load_groups_cache().get("groups", {}).values():
        for g in gs:
            if n in (_norm_group(g.get("name")), _norm_group(g.get("slug"))):
                return g.get("slug") or group_slug(t)
    return group_slug(t)


def same_group(a: str, b: str) -> bool:
    """Одна ли это группа: код из адреса или название как на сайте/в Excel («ИБ/б-25-2-о» и «ib-b-25-2-o» — одна)."""
    if not a or not b:
        return True                         # в старых файлах группа могла не записываться — считаем своими
    key = lambda g: group_slug(resolve_group(g)).replace("-", "")       # «ИБ/б-25-2о» в Excel и «ib-b-25-2-o» на сайте — одна группа
    return a == b or key(a) == key(b)


class GroupNotFound(mo.MoodleError):
    """На сайте расписания нет страницы такой группы (опечатка в коде или группы больше нет)."""


def group_name(slug: str) -> str:
    for gs in load_groups_cache().get("groups", {}).values():
        for g in gs:
            if g.get("slug") == slug:
                return g.get("name", "")
    return ""


def fetch_departments(c, slug=DEFAULT_GROUP) -> tuple[list, str]:
    """Отделы (институты/факультеты) со страницы группы: они есть прямо в HTML сайта."""
    r = c.request("GET", f"{SEVSU_BASE}/groups/{slug}", kind="page")
    soup = BeautifulSoup(c._text(r), mo.PARSER)
    deps = [{"id": o.get("value", ""), "name": mo.clean_text(o.get_text())}
            for o in soup.select("#department-select option") if o.get("value")]
    m = re.search(r"\bdepartment\s*:\s*['\"](\d+)['\"]", c._text(r))
    return deps, (m.group(1) if m else "")


def fetch_groups(c, dept: str, section=0) -> list:
    r = c.request("GET", f"{SEVSU_BASE}/api/groups?" + urlencode({"v": SEVSU_API_V, "section": section, "department": dept}),
                  kind="ajax", headers=FRESH_SCHEDULE)
    d = json.loads(c._text(r))
    return [{"name": g.get("group_name", ""), "slug": g.get("group_slug", ""), "weeks": g.get("weeks") or []}
            for g in d.get("groups", [])] if d.get("ok") else []


def academic_week1(today: date | None = None, start_year: int | None = None) -> date:
    """Понедельник недели, в которую попало 1 сентября (так нумерует недели сайт СевГУ: «Неделя 1 (31.08-06.09)»)."""
    t = today or date.today()
    y = start_year or (t.year if t.month >= 8 else t.year - 1)
    d = date(y, 9, 1)
    return d - timedelta(days=d.weekday())


def sevsu_lesson(x: dict) -> dict:
    """Пара из ответа /api/schedule → формат программы."""
    n = int(x.get("n") or 0)
    st, en = BELLS.get(n, ("", ""))
    sg = str(x.get("subgroup") if x.get("subgroup") is not None else "0").strip()
    t = x.get("type")
    if isinstance(t, str) and t.strip().isdecimal():
        t = int(t)
    typ = SEVSU_TYPES[t] if isinstance(t, int) and 0 <= t < len(SEVSU_TYPES) else str(t or "")
    room = mo.clean_text(x.get("location") or "")
    if room.lower() in ("д", "дист", "до", "дистант"):
        room = "Дистанционно"
    le = {"date": str(x.get("date", ""))[:10], "start": st, "end": en, "pair": n,
          "subject": mo.clean_text(x.get("lesson") or ""), "type": typ, "teacher": mo.clean_text(x.get("teacher") or ""),
          "room": room, "address": "", "subgroup": sg if sg.isdigit() and sg != "0" else "",
          "stream": "" if sg.isdigit() else sg, "note": ""}
    le["kind"] = kind_of(typ)
    return le


def _fmt_iso_msk(s: str) -> str:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(MSK).strftime("%d.%m.%Y %H:%M")
    except (ValueError, AttributeError):
        return s or ""


def _schedule_revision(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=MSK)


# ── личное расписание timetable.sevsu.ru: «2. Предмет. Лекц., Иванов И. И. (I-В-411) (группа / Уч.гр. поток)» ──
_DAY_HDR = re.compile(r"^(?:(понедельник|вторник|среда|четверг|пятница|суббота|воскресенье|сегодня|завтра|вчера)"
                      r"\s*[•·,\-–—|]?\s*)?(\d{1,2})\s+(январ|феврал|март|апрел|ма|июн|июл|август|сентябр|октябр|ноябр|декабр)"
                      r"[а-яё]*\.?(?:\s+(\d{4}))?(?:\s*г\.?)?(?:\s*[•·,\-–—|]?\s*(понедельник|вторник|среда|четверг|пятница|суббота|воскресенье))?$", re.I)
_PAIR_START = re.compile(r"^([1-8])\s*(?:[.)]|пара\b[.:,]?)\s*(.*)$", re.I)
_SUBG_MARK = re.compile(r"(?:^|\s)(I{1,3}|[1-3])\s*(?:-?я\s*)?(?:подгрупп\w*|п/г)\s*:?", re.I)
_TYPE_ABBR = re.compile(r"(?:^|[.,;]\s*)(лекц\w*\.?|лек\.|л\.|пз|пр\.?|практ\w*\.?|лз|лр|лаб\w*\.?|сем\w*\.?|"
                        r"дифференцированн\w*\s+зач[её]т|зач[её]т(?:\s+дифференцированн\w*)?|"
                        r"консультаци\w*\s+перед\s+экзамен\w*|экз\w*\.?|конс\w*\.?)\s*(?=[,;(]|$)", re.I)
_NO_LESSONS = re.compile(r"нет занятий|занятий нет|выходной", re.I)


def _norm_type(t: str) -> str:
    t = (t or "").lower().strip(" .")
    if re.match(r"лаб|лз|лр", t):
        return "Лабораторная (ЛЗ)"
    if re.match(r"пр|пз|практ", t):
        return "Практика (ПЗ)"
    if re.match(r"лек|л$", t):
        return "Лекция"
    if t.startswith("сем"):
        return "Семинар"
    if "дифференцирован" in t:
        return "Дифференцированный зачёт"
    if "перед экзамен" in t:
        return "Консультация перед экзаменом"
    if t.startswith("зач"):
        return "Зачёт"
    if t.startswith("экз"):
        return "Экзамен"
    if t.startswith("конс"):
        return "Консультация"
    return t


def _year_for(month: int, day: int, ref: date) -> date | None:
    best = None
    for y in (ref.year - 1, ref.year, ref.year + 1):
        try:
            d = date(y, month, day)
        except ValueError:
            continue
        if best is None or abs((d - ref).days) < abs((best - ref).days):
            best = d
    return best


def _pair_part(text: str, own_group: str = "") -> dict:
    """«Физические основы защиты информации. ЛЗ, Серяк Е. С. (I-А-503) (ИБ/б-25-2-о / Уч.гр. ОТРИБ/б-25-1-о)»"""
    groups = re.findall(r"\(([^()]*)\)", text)
    main = mo.clean_text(re.sub(r"\([^()]*\)", " ", text))
    room = next((g.strip() for g in groups if "/" not in g and re.search(r"\d|дист|онлайн|^\s*д\s*$|спорт|стадион|бассейн", g, re.I)), "")
    if room.lower() in ("д", "дист"):
        room = "Дистанционно"
    stream = ""
    for g in groups:
        m = re.search(r"уч\.?\s*гр\.?\s*:?\s*([^/;,]+/[^/;,\s]+)", g, re.I)
        if m:
            stream = m.group(1).strip()
        elif "/" in g and not stream:
            cand = [c.strip() for c in g.split(" / ") if c.strip()]
            other = [c for c in cand if c.lower() != own_group.lower() and group_slug(c) != group_slug(own_group)]
            if other and len(cand) > 1:
                stream = other[-1]
    subject, typ, teacher = main, "", ""
    m = _TYPE_ABBR.search(main)
    if m:
        subject, typ, teacher = main[:m.start()], _norm_type(m.group(1)), main[m.end():]
    else:
        mt = re.search(r",\s*([А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+[А-ЯЁ]\.\s?[А-ЯЁ]\.?|"
                       r"[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+)\s*$", main)
        if mt:
            subject, teacher = main[:mt.start()], mt.group(1)
    return {"subject": subject.strip(" .,;:"), "type": typ, "teacher": teacher.strip(" ,;:"), "room": room, "stream": stream}


def parse_pairs(html_text: str, ref: date | None = None, own_group: str = "") -> tuple[list[dict], dict]:
    """Личное расписание: дни-заголовки («Понедельник • 2 ноября») и пары «N. Предмет. Тип, Преподаватель (ауд.)»."""
    ref = ref or date.today()
    lines = _page_lines(html_text, numbered=True)
    info = {"week": None, "days": [], "empty_days": []}
    m = re.search(r"(\d{1,2})\s*(?:-?я)?\s*недел|недел[яи]\s*№?\s*(\d{1,2})", " ".join(lines[:300]), re.I)
    if m:
        info["week"] = int(m.group(1) or m.group(2))
    lessons, cur_date, buf = [], None, None

    def flush():
        nonlocal buf
        if not buf or not cur_date:
            buf = None
            return
        n, text = buf
        tm = re.search(rf"{_TIME}\s*[-–—]\s*{_TIME}", text)
        st, en = BELLS.get(n, ("", ""))
        if tm:
            st, en = f"{int(tm.group(1)):02d}:{tm.group(2)}", f"{int(tm.group(3)):02d}:{tm.group(4)}"
            text = text[:tm.start()] + " " + text[tm.end():]
        marks = list(_SUBG_MARK.finditer(text))
        parts = []
        if marks:
            head = text[:marks[0].start()].strip(" .,;:")
            if len(head) > 3:
                parts.append(("", head))
            for i, mk in enumerate(marks):
                seg = text[mk.end(): marks[i + 1].start() if i + 1 < len(marks) else len(text)]
                sg = mk.group(1).upper()
                parts.append(({"I": "1", "II": "2", "III": "3"}.get(sg, sg), seg))
        else:
            parts.append(("", text))
        for sg, seg in parts:
            p = _pair_part(seg, own_group)
            if not p["subject"] or len(p["subject"]) < 2:
                continue
            le = {"date": cur_date, "start": st, "end": en, "pair": n, "subject": p["subject"], "type": p["type"],
                  "teacher": p["teacher"], "room": p["room"], "address": "", "subgroup": sg, "stream": p["stream"], "note": ""}
            le["kind"] = kind_of(le["type"])
            lessons.append(le)
        buf = None

    for ln in lines:
        s = ln.strip().lstrip("•· ").strip()
        low = s.lower()
        hd = _DAY_HDR.match(low)
        dm = _DATE_FULL.match(s)
        if hd or dm:
            flush()
            if hd:
                mon = next(v for k, v in MONTHS.items() if hd.group(3).lower().startswith(k))
                d = date(int(hd.group(4)), mon, int(hd.group(2))) if hd.group(4) else _year_for(mon, int(hd.group(2)), ref)
            else:
                d = date(int(dm.group(3)), int(dm.group(2)), int(dm.group(1)))
            cur_date = d.isoformat() if d else None
            if cur_date:
                info["days"].append(cur_date)
            continue
        if _NO_LESSONS.search(low) and len(s) < 60:
            flush()
            if cur_date:
                info["empty_days"].append(cur_date)
            continue
        pm = _PAIR_START.match(s)
        if pm and cur_date and (re.search(r"[а-яё]{3}", pm.group(2), re.I) or not pm.group(2)):
            flush()
            buf = (int(pm.group(1)), pm.group(2))
            continue
        if buf is not None and not _NOISE.search(s):
            buf = (buf[0], (buf[1] + " " + s).strip())
    flush()
    return lessons, info


WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
WD_SHORT = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}
MONTHS = {"январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6, "июл": 7, "август": 8,
          "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12}

_DATE_FULL = re.compile(r"^(?:[а-яё]+[,\s]+)?(\d{1,2})\.(\d{1,2})\.(\d{4})(?:\s*г\.?)?(?:[,\s]+[а-яё]+)?(?:\s*\((?:сегодня|завтра|вчера)\))?$", re.I)
_DATE_SHORT = re.compile(r"^(?:(понедельник|вторник|среда|четверг|пятница|суббота|воскресенье|пн|вт|ср|чт|пт|сб|вс)[,\s]+)"
                         r"(\d{1,2})\.(\d{1,2})\.?$", re.I)
_DATE_WORDS = re.compile(r"^(?:[а-яё]+[,\s]+)?(\d{1,2})\s+(январ|феврал|март|апрел|ма|июн|июл|август|сентябр|октябр|ноябр|декабр)"
                         r"[а-яё]*(?:\s+(\d{4}))?(?:[,\s]+[а-яё]+)?$", re.I)
_TIME = r"([01]?\d|2[0-3])[:.]([0-5]\d)"
_TIME_LINE = re.compile(rf"^(?:\d\s*пара[,:\s]*)?{_TIME}(?:\s*(?:[-–—]|до)?\s*{_TIME})?$", re.I)
_TYPE_PURE = re.compile(r"^(лекци[яи]|лекционное занятие|практика|практическое занятие|практическ\w+ работа|семинар\w*|"
                        r"лабораторн\w+ (?:работа|занятие)|лабораторная|зач[её]т\w*(?: с оценкой)?|дифференцированный зач[её]т|"
                        r"экзамен|консультаци[яи]|курсов\w+ (?:работа|проект)|контрольн\w+ (?:работа|точка)|"
                        r"самостоятельная работа|лк|пз|лз|лр|пр)\b\.?(\s*[(\[].*[)\]])?$", re.I)
_SUBGROUP = re.compile(r"подгрупп\w*\s*№?\s*(\d+)|(\d+)\s*(?:-?я\s*)?подгрупп|п/г\s*(\d+)", re.I)
_TEACHER = re.compile(r"^(?:(?:доц|проф|ст\.?\s*преп|преп|асс)\w*\.?\s+)?"
                      r"(?:[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+[А-ЯЁ][а-яё]+\s+[А-ЯЁ][а-яё]+|"
                      r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?\s+[А-ЯЁ]\.\s?[А-ЯЁ]\.)$")
_ROOM = re.compile(r"·|\bауд\.?|\bкорп|\bкаб\.?|\b[IVX]{1,4}-[А-ЯA-Z]-?\d|\b[А-ЯA-Z]?-?\d{3,4}[а-я]?\b|ул\.|"
                   r"\bонлайн\b|дистанц|спортзал|стадион|бассейн", re.I)
_NOISE = re.compile(r"скинуть друзьям|telegram|телеграм|₽|попробовать|уведомлени|копировать|в избранное|загрузка|"
                    r"показать расписание|расписание актуально|поделиться|подписаться", re.I)


# ════════════════════════════════════════════════════════════════════════════
#  РАЗБОР СТРАНИЦЫ В СПИСОК ПАР (по тексту — не зависит от вёрстки)
# ════════════════════════════════════════════════════════════════════════════
def kind_of(lesson_type: str) -> str:
    t = (lesson_type or "").lower()
    if re.search(r"лаборатор|\bлз\b|\bлр\b", t):
        return "lab"
    if re.search(r"практи|семинар|\bпз\b|\bпр\b", t):
        return "practice"
    if re.search(r"лекци|\bлк\b", t):
        return "lecture"
    if re.search(r"экзамен|зач[её]т|контрольн|консультац", t):
        return "exam"
    return "other"


def _page_lines(html_text: str, numbered=False) -> list[str]:
    soup = BeautifulSoup(html_text or "", mo.PARSER)
    for t in soup(["script", "style", "noscript", "svg", "template", "head"]):
        t.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    if numbered:
        for ol in soup.find_all("ol"):
            n = ol.get("start", "1")
            n = int(n) if str(n).isdecimal() else 1
            for li in ol.find_all("li", recursive=False):
                value = li.get("value", "")
                n = int(value) if str(value).isdecimal() else n
                if 1 <= n <= 8 and not _PAIR_START.match(li.get_text(" ", strip=True)):
                    li.insert(0, f"{n}.")
                n += 1
    lines = [mo.clean_text(x) for x in soup.get_text("\n").split("\n")]
    out = []
    for ln in lines:
        if not ln:
            continue
        # «I-В-411» + «· ул. Университетская, 33» (ссылка и текст рядом) — склеиваем обратно
        if out and (ln.startswith(("·", ",", "—")) or out[-1].endswith(("·", ","))):
            out[-1] = f"{out[-1]} {ln}".strip()
        else:
            out.append(ln)
    return out


def parse_lessons(html_text: str, source: str, year_hint: int | None = None) -> tuple[list[dict], dict]:
    """Ищет в тексте страницы даты, время пар и поля пар. → (пары, сведения о странице)."""
    lines = _page_lines(html_text)
    info = {"week": None}
    m = re.search(r"неделя\s*№?\s*(\d{1,2})\b", " ".join(lines[:400]), re.I)
    if m:
        info["week"] = int(m.group(1))
    year_hint = year_hint or date.today().year
    lessons, cur_date, cur = [], None, None

    def flush():
        nonlocal cur
        if cur and cur.get("subject") and cur.get("date"):
            lessons.append(cur)
        cur = None

    i = 0
    while i < len(lines):
        ln = lines[i]
        low = ln.lower().strip(" ,.")
        d = None
        m = _DATE_FULL.match(ln)
        if m:
            d = _mkdate(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        else:
            m = _DATE_SHORT.match(ln)
            if m:
                d = _mkdate(year_hint, int(m.group(3)), int(m.group(2)))
            else:
                m = _DATE_WORDS.match(ln)
                if m:
                    mon = next((v for k, v in MONTHS.items() if m.group(2).lower().startswith(k)), None)
                    if mon:
                        d = _mkdate(int(m.group(3) or year_hint), mon, int(m.group(1)))
        if d:
            flush()
            cur_date = d
            i += 1
            continue
        if low in WEEKDAYS:
            flush()
            i += 1
            continue
        tm = _TIME_LINE.match(ln)
        if tm:
            start = f"{int(tm.group(1)):02d}:{tm.group(2)}"
            end = f"{int(tm.group(3)):02d}:{tm.group(4)}" if tm.group(3) else ""
            used = 1
            if not end and i + 1 < len(lines):           # «10:10» и «11:40» в разных строках
                tm2 = re.fullmatch(_TIME, lines[i + 1])
                if tm2:
                    end, used = f"{int(tm2.group(1)):02d}:{tm2.group(2)}", 2
            flush()
            cur = {"date": cur_date, "start": start, "end": end, "subject": "", "type": "", "subgroup": "",
                   "room": "", "address": "", "teacher": "", "note": "", "src": [source]}
            i += used
            continue
        if cur is None or _NOISE.search(ln) or len(ln) > 200:
            i += 1
            continue
        sg = _SUBGROUP.search(ln)
        if _TYPE_PURE.match(ln) and not cur["type"]:
            cur["type"] = re.sub(r"\s*[(\[].*$", "", ln).strip()
            if sg:
                cur["subgroup"] = next(x for x in sg.groups() if x)
        elif not cur["subject"]:
            cur["subject"] = ln
        elif not cur["room"] and _ROOM.search(ln) and not _TEACHER.match(ln):
            room, _, addr = ln.partition("·")
            cur["room"], cur["address"] = room.strip(" ,"), addr.strip(" ,")
        elif not cur["teacher"] and _TEACHER.match(ln):
            cur["teacher"] = ln
        elif not cur["type"] and re.search(r"лекци|практи|лаборатор|семинар|зач[её]т|экзамен", ln, re.I) and len(ln) < 60:
            cur["type"] = re.sub(r"\s*[(\[].*$", "", ln).strip()
            if sg:
                cur["subgroup"] = next(x for x in sg.groups() if x)
        elif sg and not cur["subgroup"]:
            cur["subgroup"] = next(x for x in sg.groups() if x)
        else:
            cur["note"] = (cur["note"] + "; " + ln).strip("; ") if len(cur["note"]) < 200 else cur["note"]
        i += 1
    flush()
    for le in lessons:
        le["kind"] = kind_of(le["type"])
    return lessons, info


def _mkdate(y, m, d):
    try:
        return date(y, m, d).isoformat()
    except ValueError:
        return None


def lesson_key(le: dict) -> str:
    subj = re.sub(r"[^а-яёa-z0-9]", "", le.get("subject", "").lower())[:40]
    return f"{le['date']}|{le['start']}|{subj}|{le.get('subgroup', '') or le.get('stream', '')}"


def _lesson_text(value) -> str:
    return " ".join(str(value or "").casefold().split())


# Поток определяет, кому показывать занятие. Одна лекция может быть записана для нескольких потоков.
_OCCURRENCE_FIELDS = ("date", "start", "end", "subject", "type", "teacher", "room", "address", "subgroup", "note")


def _remote_room(lesson: dict) -> bool:
    return _lesson_text(lesson.get("room")) in {"дистанционно", "онлайн", "online"}


def _occurrence_key(lesson: dict) -> tuple[str, ...]:
    values = {field: _lesson_text(lesson.get(field)) for field in _OCCURRENCE_FIELDS}
    if _remote_room(lesson):
        values.update(room="дистанционно", address="")
    return tuple(values.values())


def count_lessons(lessons: list) -> int:
    return len({_occurrence_key(lesson) for lesson in lessons})


# ════════════════════════════════════════════════════════════════════════════
#  EXCEL-РАСПИСАНИЕ СевГУ: поиск ссылок на странице университета и выбор нужного файла
# ════════════════════════════════════════════════════════════════════════════
_XLS_HREF = re.compile(r"\.xlsx?(?:$|[?#])", re.I)
_XLS_ICON = re.compile(r"^file-(?:xlsx?|excel)", re.I)       # настоящая страница: <div class="icon file-xlsx"> и адрес download.php?file=…
MAX_XLSX = 40 * 1024 * 1024        # файл больше этого — не расписание, не скачиваем
EXCEL_TRY = 12                     # сколько подходящих файлов скачать по очереди, пока ищем свою группу (потом выбор запоминается)
EXCEL_META = ".excel_meta.json"    # что сохранено в «Расписание/excel»: имя, откуда, контрольная сумма, когда
LOCAL_XLSX = "local.xlsx"          # файл, который человек выбрал на своём устройстве


def is_sevsu_url(url: str) -> bool:
    """Скачиваем только с https-адресов sevsu.ru (в окне можно вставить любую ссылку — чужие сайты не трогаем)."""
    try:
        p = urlparse(url)
    except ValueError:
        return False
    h = (p.hostname or "").lower()
    return p.scheme == "https" and (h == "sevsu.ru" or h.endswith(".sevsu.ru"))


def _txt(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True) if hasattr(el, "get_text") else str(el or "")).strip()


def _file_key(name: str) -> str:
    """«fit_25_b_o11.11.xlsx» → «fit_25_b_o»: у файла в имени дата обновления, поэтому сравниваем без неё."""
    stem = re.sub(r"\.xlsx?$", "", name or "", flags=re.I)
    return re.sub(r"[\d.\-_ ]+$", "", stem).lower()


def _is_excel_link(a, href: str) -> bool:
    """Ссылка на Excel: либо в адресе .xls/.xlsx, либо (как на sevsu.ru/univers/shedule) значок file-xlsx внутри ссылки —
    адрес там без расширения: /univers/shedule/download.php?file=…"""
    return bool(_XLS_HREF.search(href)) or a.find(class_=_XLS_ICON) is not None or \
        any(_XLS_ICON.match(c) for c in (a.get("class") or []))


def _site_ctx(a) -> list[str]:
    """Заголовки вокруг ссылки на странице sevsu.ru/univers/shedule (сверху вниз): учебный год → вид расписания →
    институт/факультет → семестр. Возвращает [], если страница устроена иначе — тогда работает обход соседних блоков."""
    out = []
    for cls, sel in (("schedule-table", ".schedule-table__title"), ("schedule-table__column", ".schedule-table__column-name"),
                     ("document-accordion", ".document-accordion__header h4, .document-accordion__header h3"),
                     ("document-link__group", ".document-link__group-name")):
        box = a.find_parent(class_=cls)
        h = box.select_one(sel) if box is not None else None
        t = _txt(h) if h is not None else ""
        if t and t not in out:
            out.append(t[:120])
    return out


def find_excel_links(html_text: str, base: str) -> list[dict]:
    """Все ссылки на xls/xlsx на странице: {url, file, text, ctx (заголовки сверху вниз), col}.
    Страницу сайт может строить как угодно (раскрывающиеся списки, таблица), поэтому заголовки берём из
    соседних блоков перед ссылкой, а у таблицы — ещё название строки и столбца."""
    soup = BeautifulSoup(html_text or "", "html.parser")
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = htmllib.unescape(a["href"]).strip()
        if not _is_excel_link(a, href):
            continue
        url = urljoin(base, href)
        if url in seen:
            continue
        seen.add(url)
        text, col = _txt(a), ""
        td = a.find_parent(["td", "th"])
        if td is not None:
            tr = td.find_parent("tr")
            table = td.find_parent("table")
            cells = tr.find_all(["td", "th"], recursive=False) if tr else []
            if cells and tr and table:
                row_label = _txt(cells[0]) if cells[0] is not td else ""
                idx = cells.index(td) if td in cells else -1
                head = table.find("tr")
                hcells = head.find_all(["td", "th"], recursive=False) if head else []
                if head is not tr and 0 <= idx < len(hcells):
                    col = _txt(hcells[idx])[:120]
                if row_label and (len(re.sub(r"[^A-Za-zА-Яа-я]", "", text)) <= 6 or re.fullmatch(r"(?i)(скачать|xlsx?|excel|файл)", text)):
                    text = row_label[:120]
        chain = _site_ctx(a)
        if not chain:
            node = a
            for _ in range(10):
                for sib in node.previous_siblings:
                    if not hasattr(sib, "find_all"):
                        continue
                    if sib.find("a", href=_XLS_HREF) or (sib.name == "a" and _XLS_HREF.search(sib.get("href", ""))) \
                            or sib.find(class_=_XLS_ICON) is not None:
                        break                               # дошли до соседнего блока со своими ссылками
                    t = _txt(sib)
                    if t and len(t) <= 120:
                        chain.append(t)
                parent = node.parent
                if parent is None or getattr(parent, "name", "") in ("[document]", "html", "body"):
                    break
                node = parent
            chain = [c for c in dict.fromkeys(reversed(chain))][:4]
        name = Path(unquote(urlparse(url).path)).name
        out.append({"url": url, "file": name if _XLS_HREF.search(name) else "", "text": text[:120], "col": col, "ctx": chain[:4]})
        if len(out) >= 400:
            break
    return out


def excel_course(group: str, today: date | None = None) -> tuple[int, str]:
    """Курс и ступень по названию группы: «ИБ/б-25-2-о» осенью 2026 → (2, «бакалавр»). Не поняли — (0, «»)."""
    parts = group_slug(group).split("-")
    t = today or date.today()
    if len(parts) >= 4 and parts[2].isdigit() and len(parts[2]) == 2:
        start = t.year if t.month >= 8 else t.year - 1
        word = {"b": "бакалавр", "m": "магистр", "s": "специалит", "a": "аспирант"}.get(parts[1], "")
        return start - (2000 + int(parts[2])) + 1, word
    return 0, ""


def _semester_of(text: str) -> int:
    m = re.search(r"(?<![A-Za-zА-Яа-я])(III|II|I|IV|[1-4])\s*[-–]?\s*(?:й\s*)?семестр", text or "", re.I)
    if not m:
        return 0
    return {"i": 1, "ii": 2, "iii": 3, "iv": 4}.get(m.group(1).lower()) or int(m.group(1))


def rank_excel(links: list[dict], group: str, today: date | None = None) -> list[dict]:
    """Файлы по убыванию «похожести» на нужный: курс и ступень группы, текущий семестр, «учебные занятия»."""
    t = today or date.today()
    course, level = excel_course(group, t)
    cur_sem = 1 if (t.month >= 8 or t.month == 1) else 2
    scored = []
    for i, l in enumerate(links):
        blob = " ".join([l.get("text", ""), l.get("col", ""), *l.get("ctx", []), l.get("file", "")]).lower()
        sc = 0
        if course and re.search(rf"(?<!\d){course}\s*[- ]?\s*(?:й\s*)?курс", blob):
            sc += 4
        if level and level in blob:
            sc += 4
        sem = _semester_of(blob)
        if sem and sem % 2 == cur_sem % 2:
            sc += 2
        if "учебн" in blob and "занят" in blob:
            sc += 1
        zf = bool(re.search(r"(?<![а-яa-z])зфо", blob))            # «ЗФО» отдельным словом (не «ОЗФО»)
        form = group_slug(group).split("-")[4] if len(group_slug(group).split("-")) >= 5 else ""
        if re.search(r"сесси|аттестац|экзамен", blob) and not (form == "z" and zf):   # у заочников сессия — их основное расписание
            sc -= 3
        if form == "z":
            sc += 3 if zf else -1
        elif form in ("o", "oz") and zf:
            sc -= 3
        scored.append((-sc, i, l))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [dict(l, score=-n) for n, _, l in scored]


def link_sig(l: dict) -> dict:
    return {"text": l.get("text", ""), "col": l.get("col", ""), "ctx": list(l.get("ctx", [])), "fkey": _file_key(l.get("file", ""))}


def _stable_ctx(ctx) -> list:
    """Заголовки без учебного года и семестра: в новом году и в новом семестре файл лежит в том же месте страницы."""
    return [c for c in (ctx or []) if not re.search(r"учебн\w*\s+год|\d{4}\s*[-–]\s*\d{4}|семестр", c, re.I)]


def match_sig(links: list[dict], sig: dict | None, today: date | None = None) -> dict | None:
    """Найти на странице тот файл, что человек выбрал раньше. Имя файла меняется (в нём дата), поэтому
    сначала сверяем «имя без даты», потом заголовки и текст ссылки; если страницу перестроили на новый год
    или семестр — те же заголовки без года и семестра (из нескольких семестров берём текущий)."""
    if not sig:
        return None
    fk = sig.get("fkey") or ""
    same = [l for l in links if fk and _file_key(l.get("file", "")) == fk]
    if len(same) == 1:
        return same[0]
    pool = same or links
    exact = [l for l in pool if l.get("text") == sig.get("text") and l.get("col", "") == sig.get("col", "")
             and list(l.get("ctx", [])) == list(sig.get("ctx", []))]
    if exact:
        return exact[0]
    stable = [l for l in pool if l.get("text") == sig.get("text") and l.get("col", "") == sig.get("col", "")
              and _stable_ctx(l.get("ctx")) == _stable_ctx(sig.get("ctx")) and _stable_ctx(sig.get("ctx"))]
    if len(stable) > 1:                       # одна и та же строка в разных семестрах: берём семестр сезона
        t = today or date.today()
        cur = 1 if (t.month >= 8 or t.month == 1) else 2
        best = [l for l in stable if (_semester_of(" ".join(l.get("ctx", []))) or 0) % 2 == cur % 2]
        stable = best or stable
    if stable:
        return stable[0]
    loose = [l for l in pool if l.get("text") == sig.get("text") and l.get("col", "") == sig.get("col", "")]
    return loose[0] if len(loose) == 1 else (same[0] if same else None)


# ════════════════════════════════════════════════════════════════════════════
#  ЗАГРУЗКА СТРАНИЦ: обычный запрос, при необходимости — рендер в Edge/Chrome
# ════════════════════════════════════════════════════════════════════════════
def _browser_cmd(browser, prof, extra):
    return [str(browser), "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--mute-audio", "--no-sandbox", f"--user-data-dir={prof}",
            f"--user-agent={mo.USER_AGENT}", "--lang=ru-RU", "--virtual-time-budget=15000",
            "--run-all-compositor-stages-before-draw", *extra]


def render_dom(browser, url: str, timeout=45) -> str | None:
    """Открывает страницу в фоновом Edge/Chrome (выполняется JavaScript, как в обычном браузере) и отдаёт итоговый HTML."""
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryDirectory(prefix="mo-dom-") as prof:
        try:
            proc = subprocess.Popen(_browser_cmd(browser, prof, ["--dump-dom", url]), stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, **kw)
            try:
                out, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                mo._kill_tree(proc)
                out, _ = proc.communicate(timeout=10)
        except OSError:
            return None
    text = (out or b"").decode("utf-8", "replace").strip()
    return text if "<" in text else None


def print_url_pdf(browser, url: str, pdf_path: Path, timeout=45) -> bool:
    """Снимок страницы «как на сайте» в PDF (рендер в фоновом браузере)."""
    tmp = pdf_path.with_name(pdf_path.name + ".tmp")
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryDirectory(prefix="mo-pdf-") as prof:
        try:
            proc = subprocess.Popen(_browser_cmd(browser, prof, ["--no-pdf-header-footer", "--print-to-pdf-no-header",
                                                                 f"--print-to-pdf={os.path.abspath(str(tmp))}", url]),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                mo._kill_tree(proc)
        except OSError:
            return False
    if mo.fexists(tmp) and mo.fsize(tmp) > 0:
        mo.freplace(tmp, pdf_path)
        return True
    mo.funlink(tmp)
    return False


def _with_base(html_text: str, url: str) -> str:
    """Чтобы картинки и стили снимка подтягивались с сайта, когда есть интернет."""
    p = urlparse(url)
    base = f'<base href="{urlunparse((p.scheme, p.netloc, "/", "", "", ""))}">'
    if re.search(r"<head[^>]*>", html_text, re.I):
        return re.sub(r"(<head[^>]*>)", r"\1" + base.replace("\\", "\\\\"), html_text, count=1, flags=re.I)
    return base + html_text


# ════════════════════════════════════════════════════════════════════════════
#  ПЕРИОДЫ
# ════════════════════════════════════════════════════════════════════════════
def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def semester_end(d: date) -> date:
    if d.month >= 8:
        return date(d.year + 1, 1, 31)      # осенний семестр + зимняя сессия
    if d.month == 1:
        return date(d.year, 1, 31)
    return date(d.year, 7, 15)              # весенний семестр + летняя сессия


def resolve_range(kind: str, start: str | None = None, end: str | None = None, today: date | None = None):
    today = today or date.today()
    mon = monday(today)
    if kind == "week":
        return mon, mon + timedelta(days=6)
    if kind == "next":
        return mon + timedelta(days=7), mon + timedelta(days=13)
    if kind == "2weeks":
        return mon, mon + timedelta(days=13)
    if kind == "month":
        return mon, mon + timedelta(days=34)
    if kind == "semester":
        return mon, semester_end(today)
    if kind == "session":
        finish = semester_end(today)
        first = date(finish.year - 1, 12, 1) if finish.month == 1 else date(finish.year, 5, 1)
        return max(mon, first), finish
    a = date.fromisoformat(start) if start else mon
    b = date.fromisoformat(end) if end else a + timedelta(days=6)
    if b < a:
        a, b = b, a
    return a, b


# ════════════════════════════════════════════════════════════════════════════
#  СБОР
# ════════════════════════════════════════════════════════════════════════════
class ScheduleJob:
    def __init__(self, out_dir: Path, group: str, sources: list[str], rep: mo.Reporter, control: mo.Control,
                 urls: dict | None = None, pdf=True, use_system_proxy=False, page_delay=mo.PAGE_DELAY,
                 creds=None, cookies=None, excel=None, profile: str | None = None, source_settings=None, progress=None):
        """profile — код группы чужого расписания: всё складывается в Расписание/Другие группы/<код>/, свои данные не трогаем."""
        self.profile = profile or None
        self.own = not self.profile
        self.root = Path(out_dir) / SCHEDULE_DIR / ((OTHER_DIR + "/" + self.profile) if self.profile else "")
        self.group = resolve_group((group or "").strip())
        if not self.group:
            raise mo.MoodleError("не выбрана группа — укажите её в расписании («Группа и источники»)")
        self.catalog = source_catalog(source_settings) if source_settings is not None else SOURCES
        self.sources = [s for s in self.catalog if s in sources]
        self.urls = {k: (urls or {}).get(k) or v["url"] for k, v in self.catalog.items()}
        self.rep, self.control = rep, control
        self.progress = progress or (lambda *args, **kwargs: None)
        self.pdf = pdf
        self.browser = mo.find_browser()
        self.use_system_proxy = use_system_proxy
        self.page_delay = page_delay
        self.clients = {}
        self.stats = {"pages": 0, "lessons": 0, "snapshots": 0}
        self.browser_fail = 0
        self.creds = creds                  # (логин, пароль) учётной записи СевГУ — для личного расписания
        self.cookies = cookies or []        # сохранённые cookie единого входа (чтобы не вводить пароль каждый раз)
        self.cookies_out = None             # свежие cookie после входа — программа сохранит их в зашифрованное хранилище
        self.site_info = {}
        self.excel = dict(excel or {})     # выбор Excel-файла: {"mode": "site"/"local", "sig": {...}, "name": "…"}
        self.excel_out = None              # если файл нашли сами — запомнить выбор (его сохранит вызывающий)
        self.excel_report = None           # что вышло с Excel: {state: new/same/updated/stale/local, name, added, removed, reason, saved}
        self.errors = {}                   # источник → почему не получилось (чтобы показать человеку, а не только в журнале)

    def _browser_result(self, ok):
        """Если фоновый браузер дважды подряд не справился — отключаем его до конца, чтобы не ждать зря."""
        self.browser_fail = 0 if ok else self.browser_fail + 1
        if self.browser_fail >= 2 and self.browser:
            self.browser = None
            self.rep.log("  фоновый браузер не отвечает — дальше без снимков PDF и рендера страниц", "warn")

    def client(self, url):
        host = urlparse(url).netloc
        if host not in self.clients:
            p = urlparse(url)
            self.clients[host] = mo.MoodleClient(f"{p.scheme}://{p.netloc}", page_delay=self.page_delay,
                                                 wait_minutes=15, control=self.control, reporter=self.rep,
                                                 use_system_proxy=self.use_system_proxy)
        return self.clients[host]

    def fetch(self, url) -> tuple[str | None, str]:
        """→ (html, способ). Сначала обычный запрос; если пар не видно — рендер в браузере."""
        html_text, how = None, "http"
        try:
            c = self.client(url)
            r = c.request("GET", url, kind="page", headers=FRESH_SCHEDULE)
            if r.status_code < 400:
                html_text = c._text(r)
            else:
                self.rep.log(f"  {urlparse(url).netloc} ответил {r.status_code}", "warn")
        except (mo.NetworkDown, mo.Stopped):
            raise
        except Exception as e:
            self.rep.log(f"  не открылось обычным запросом ({mo.describe_error(e)})", "debug")
        if (not html_text or not parse_lessons(html_text, "x")[0]) and self.browser:
            self.control.checkpoint()
            self.rep.log("  открываю страницу через браузер (сайт строит её скриптом)…", "debug")
            dom = render_dom(self.browser, url)
            self._browser_result(bool(dom))
            if dom:
                html_text, how = dom, "browser"
        self.stats["pages"] += 1
        return html_text, how

    def snapshot(self, source, label, url, html_text, pdf=True):
        d = self.root / "снимки" / source
        mo.fmkdir(d)
        name = mo.safe_filename(label)
        if html_text:
            mo.write_text_atomic(d / f"{name}.html", _with_base(html_text, url))
            self.stats["snapshots"] += 1
        if self.pdf and self.browser and pdf:
            self.control.checkpoint()
            ok = print_url_pdf(self.browser, url, d / f"{name}.pdf")
            self._browser_result(ok)
            if ok:
                self.stats["snapshots"] += 1

    def run(self, kind="2weeks", start=None, end=None) -> dict:
        a, b = resolve_range(kind, start, end)
        self.rep.log(f"Расписание группы {self.group}: {a:%d.%m.%Y} — {b:%d.%m.%Y}, источники: {', '.join(self.sources)}")
        mo.fmkdir(self.root)
        results = {}
        self.excel_links_seen = []
        self.excel_selected_url = ""
        self.public_unconfirmed_weeks = set()
        self.public_pdfs = None
        self.errors.clear()
        self.personal_unconfirmed_weeks = set()
        for i, src in enumerate(self.sources, 1):
            self.control.checkpoint()
            self.checked_weeks = None
            title = self.catalog[src]["title"]
            self.progress(f"Источник {i} из {len(self.sources)}", self.catalog[src]["short"])
            self.rep.log(f"━━━ {title} ━━━")
            try:
                if src == "schedule" and self.urls[src] == SOURCES[src]["url"]:
                    lessons = self._run_sevsu(a, b, kind)
                elif src == "timetable":
                    lessons = self._run_personal(a, b, kind)
                    if lessons is None:
                        results[src] = None
                        continue
                elif src == "excel":
                    results[src] = self._run_excel()      # сам сохраняет пары за весь файл (а не за выбранный период)
                    self.rep.log(f"  ✓ пар найдено: {results[src]}")
                    continue
                elif "{week}" in self.urls[src] or "{date}" in self.urls[src] or "{monday}" in self.urls[src]:
                    lessons = self._run_weekly(src, a, b, kind)
                else:
                    lessons = self._run_single(src, a, b)
                extra = {"url": self.urls[src]} if src not in SOURCES else None
                self._store(src, a, b, lessons, extra=extra, weeks=self.checked_weeks)
                results[src] = len(lessons)
                self.rep.log(f"  ✓ пар найдено: {len(lessons)}")
                if src == "schedule" and i < len(self.sources):
                    self.write_outputs()
                    self.progress("Расписание группы сохранено", "Проверяю дополнительные источники", saved=True)
            except (mo.NetworkDown, mo.Stopped, KeyboardInterrupt):
                raise
            except Exception as e:
                results[src] = None
                self.errors[src] = mo.describe_error(e) if not isinstance(e, GroupNotFound) else str(e)
                self.rep.log(f"  ✗ {title}: {self.errors[src]}", "error")
        if kind in ("session", "semester", "custom") and self.public_unconfirmed_weeks:
            added = self._supplement_excel_session(a, b)
            if added:
                results[SESSION_EXCEL_SRC] = added
        self.progress("Сохраняю расписание", "Обновляю офлайн-страницу и календарь")
        merged = self.write_outputs()
        if self.public_pdfs and self.browser:
            self._sevsu_pdfs(*self.public_pdfs)
        self.stats["lessons"] = count_lessons(merged)
        published = self.site_info.get("published_until", "")
        notes = []
        if published and published < b.isoformat():
            notes.append(f"Последняя известная неделя на сайте группы заканчивается {date.fromisoformat(published):%d.%m.%Y}.")
        for label, weeks in (("Публичное расписание", self.public_unconfirmed_weeks),
                             ("Личное расписание", self.personal_unconfirmed_weeks)):
            if weeks:
                dates = ", ".join(f"{m:%d.%m}" for m in sorted(weeks)[:4])
                if len(weeks) > 4:
                    dates += f" и ещё {len(weeks) - 4}"
                notes.append(f"{label}: источник не подтвердил недели с {dates}. Сохранённые данные за эти недели оставлены.")
        note = " ".join(notes)
        if note:
            self.rep.log("  " + note, "warn")
        return {"range": [a.isoformat(), b.isoformat()], "per_source": results, "total": self.stats["lessons"],
                "dir": SCHEDULE_DIR, "note": note}

    def _confirmed_schedule(self, read, initial=None, stop_if_unavailable=False):
        """Принимаем совпадение двух последовательных корректных ответов (максимум три чтения)."""
        previous = None
        for attempt in range(3):
            self.control.checkpoint()
            answer = initial if attempt == 0 and initial is not None else read(attempt)
            if answer is None:
                if stop_if_unavailable and attempt == 0:
                    break
                previous = None
                continue
            _, lessons = answer
            # Порядок строк на сайте может измениться, состав и содержимое — нет.
            signature = sorted(json.dumps(row, sort_keys=True, ensure_ascii=False) for row in lessons)
            if signature == previous:
                return answer
            previous = signature
        return None

    def _url(self, src, week=None, mon: date | None = None):
        return expand_source_url(self.urls[src], group_slug(self.group), week, mon or date.today())

    # ── Excel-таблица университета (https://www.sevsu.ru/univers/shedule/) ──
    # Файл на сайте могут заменить. Поэтому каждый раз сверяем скачанное с сохранённым (контрольная сумма):
    # «не менялся» / «обновили» (и сколько пар изменилось). Новый файл заменяет сохранённый только после
    # того, как в нём нашлась наша группа. Сайт не отвечает или страницу перестроили — остаёмся на сохранённом.
    def _run_excel(self) -> int:
        """Скачать (или взять выбранный на устройстве) xlsx, найти в нём свою группу и сохранить пары за весь файл."""
        root = self.root / "excel"
        mo.fmkdir(root)
        fs = {"state": "local" if self.excel.get("mode") == "local" else "new"}
        if self.excel.get("mode") == "local":
            p = root / LOCAL_XLSX
            if not mo.fexists(p):
                raise mo.MoodleError("выбранный на устройстве файл Excel не найден — выберите его в окне ещё раз")
            with mo.fopen(p, "rb") as f:
                data = f.read()
            name = self.excel.get("name") or LOCAL_XLSX
            self.rep.log(f"  файл с устройства: {name}")
            lessons, info = xs.parse_workbook(data, self.group)
        else:
            try:
                lessons, info, name, fs = self._excel_from_site(root)
            except (mo.Stopped, KeyboardInterrupt):
                raise
            except Exception as e:
                saved = self._excel_saved(root)
                if not saved:
                    raise
                if isinstance(e, xs.XlsxError) and (saved["meta"].get("sig") or None) != (self.excel.get("sig") or None):
                    raise        # сайт отвечает, но выбран другой файл, чем сохранённый, и нашей группы в нём нет — это ошибка выбора
                try:
                    lessons, info = xs.parse_workbook(saved["data"], self.group)
                except xs.XlsxError:
                    raise e from None                  # в сохранённом файле нашей группы нет — понятнее исходная причина
                name = saved["name"]
                when = saved["meta"].get("saved_text") or "неизвестно когда"
                reason = mo.describe_error(e)
                fs = {"state": "stale", "reason": reason, "saved": when}
                self.rep.log(f"  ⚠ Excel с сайта взять не удалось ({reason}) — остаюсь на сохранённом файле «{name}» от {when}", "warn")
        if not lessons:
            raise xs.XlsxError(f"в файле группа {info['group']} есть, но пар в ней нет — возможно, таблица ещё не заполнена")
        for le in lessons:
            le["kind"] = kind_of(le["type"])
            le["subgroup"] = "" if le["subgroup"] in ("0",) else le["subgroup"]
        self.rep.log(f"  группа {info['group']}: {info['count']} пар, {info['weeks']} недель "
                     f"({info['first'][8:]}.{info['first'][5:7]} — {info['last'][8:]}.{info['last'][5:7]}.{info['last'][:4]})")
        added, removed = self._excel_changes(lessons)
        if fs["state"] == "updated":
            fs["added"], fs["removed"] = added, removed
            self.rep.log(f"  ✎ файл на сайте обновили: пар добавилось {added}, убралось {removed}")
        elif fs["state"] == "same":
            self.rep.log("  файл на сайте не менялся")
        self.excel_report = {**fs, "name": name}
        first, last = date.fromisoformat(info["first"]), date.fromisoformat(info["last"])
        extra = {"file": name, "group": info["group"], "file_state": fs["state"],
                 "file_checked": datetime.now().strftime("%d.%m.%Y %H:%M")}
        for k in ("added", "removed", "reason"):
            if k in fs:
                extra["file_" + k] = fs[k]
        if fs["state"] == "stale":
            extra["updated"] = fs["saved"]            # данные не свежее сохранённого файла — так и показываем
        self._store("excel", first, last, lessons, extra=extra)
        return len(lessons)

    @staticmethod
    def _lesson_key(le: dict) -> tuple:
        return tuple(str(le.get(k) or "") for k in ("date", "start", "subject", "type", "room", "subgroup", "teacher"))

    def _excel_changes(self, lessons: list) -> tuple[int, int]:
        """Сколько пар добавилось и убралось по сравнению с тем, что хранилось от Excel раньше (для той же группы)."""
        try:
            with mo.fopen(self.root / "data" / "excel.json", "r", encoding="utf-8") as f:
                old = json.load(f)
        except (OSError, ValueError):
            return 0, 0
        if not isinstance(old, dict) or not same_group(str(old.get("group") or ""), self.group):
            return 0, 0
        before = {self._lesson_key(le) for le in old.get("lessons", [])}
        after = {self._lesson_key(le) for le in lessons}
        return len(after - before), len(before - after)

    # сохранённый файл: «excel/<имя>.xlsx» + «.excel_meta.json» (откуда, контрольная сумма, когда сохранён)
    def _excel_saved(self, root: Path):
        try:
            with mo.fopen(root / EXCEL_META, "r", encoding="utf-8") as f:
                meta = json.load(f)
            name = mo.safe_filename(str(meta.get("name") or ""))
            with mo.fopen(root / name, "rb") as f:
                data = f.read()
        except (OSError, ValueError, TypeError):
            return None
        if not name or hashlib.sha256(data).hexdigest() != meta.get("sha256"):
            return None                          # файл повреждён или подменён — как сохранённый не берём
        return {"data": data, "name": name, "meta": meta}

    def _excel_commit(self, root: Path, data: bytes, name: str, url: str, sig: dict | None) -> dict:
        """Положить проверенный файл на место прежнего и записать, что это за файл. → {state, …}."""
        prev = self._excel_saved(root)
        sha = hashlib.sha256(data).hexdigest()
        state = "new" if not prev else ("same" if prev["meta"].get("sha256") == sha else "updated")
        now = datetime.now()
        dest = root / name
        tmp = dest.with_name(dest.name + ".tmp")
        with mo.fopen(tmp, "wb") as f:
            f.write(data)
        mo.freplace(tmp, dest)
        for old in root.glob("*.xls*"):          # храним только последнюю таблицу
            if old.name not in (name, LOCAL_XLSX):
                try:
                    old.unlink()
                except OSError:
                    pass
        meta = {"name": name, "url": url, "sha256": sha, "size": len(data), "sig": sig or (prev["meta"].get("sig") if prev else None),
                "saved": int(now.timestamp()) if state != "same" else (prev["meta"].get("saved") or int(now.timestamp())),
                "saved_text": now.strftime("%d.%m.%Y %H:%M") if state != "same" else (prev["meta"].get("saved_text") or now.strftime("%d.%m.%Y %H:%M")),
                "checked": int(now.timestamp())}
        mo.write_text_atomic(root / EXCEL_META, json.dumps(meta, ensure_ascii=False, indent=1))
        return {"state": state, "sha": sha[:12]}

    @staticmethod
    def _disposition_name(disposition: str) -> str:
        m = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", disposition or "")
        if m:
            return unquote(m.group(1)).strip().strip('"')
        m = re.search(r'filename\s*=\s*"?([^";]+)"?', disposition or "")
        if not m:
            return ""
        raw = m.group(1).strip()
        try:                                     # заголовки приходят как latin-1: кириллица в имени — «Ð¿…»
            raw = raw.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        return raw

    def _excel_fetch(self, url: str, root: Path, referer: str, link: dict | None = None) -> tuple[bytes, str]:
        """Скачать файл во временное место и вернуть (содержимое, имя). Сохранённый файл не трогаем: заменит его
        _excel_commit, когда в новом найдётся наша группа."""
        if not is_sevsu_url(url):
            raise mo.MoodleError("ссылка на Excel ведёт не на sevsu.ru (https) — такие адреса программа не открывает")
        cand = root / f".cand-{hashlib.sha1(url.encode()).hexdigest()[:8]}.xlsx"
        self.rep.log(f"  скачиваю «{(link or {}).get('text') or Path(unquote(urlparse(url).path)).name}»")
        try:
            res = self.client(url).download(url, cand, title=(link or {}).get("text") or "расписание", referer=referer,
                                            quiet=True, max_bytes=MAX_XLSX)
            with mo.fopen(cand, "rb") as f:
                data = f.read()
        finally:
            mo.funlink(cand)
        url_name = Path(unquote(urlparse(url).path)).name if _XLS_HREF.search(urlparse(url).path or "") else ""
        label = " ".join(x for x in [(link or {}).get("text", ""), *reversed((link or {}).get("ctx", [])[-2:])] if x)
        name = next((mo.safe_filename(x) for x in (self._disposition_name(res.get("disposition", "")), url_name, label) if x), "raspisanie")
        if not name.lower().endswith((".xlsx", ".xls")):
            name += ".xlsx"
        return data, name

    def _excel_from_site(self, root: Path):
        for stale in root.glob(".cand-*"):                 # остатки прерванной загрузки
            try:
                stale.unlink()
            except OSError:
                pass
        page = self.urls.get("excel") or SOURCES["excel"]["url"]
        if _XLS_HREF.search(urlparse(page).path or ""):          # в «Адреса источников» вставили прямую ссылку на файл
            data, name = self._excel_fetch(page, root, referer=SOURCES["excel"]["url"])
            lessons, info = xs.parse_workbook(data, self.group)
            fs = self._excel_commit(root, data, name, page, None)
            return lessons, info, name, fs
        self.rep.log(f"  {page}")
        c = self.client(page)
        r = c.request("GET", page, kind="page")
        if r.status_code >= 400:
            raise mo.MoodleError(f"{urlparse(page).netloc} ответил {r.status_code}")
        links = find_excel_links(c._text(r), r.url or page)
        self.excel_links_seen = links
        if not links:
            raise mo.MoodleError("на странице расписания не нашёл ссылок на Excel. Откройте её в браузере, скопируйте адрес "
                                 "нужного файла и вставьте в «Адреса источников» (или выберите файл на устройстве)")
        self.rep.log(f"  ссылок на Excel на странице: {len(links)}")
        chosen = match_sig(links, self.excel.get("sig"))
        picked = bool(chosen)
        cands = [chosen] if chosen else rank_excel(links, self.group)[:EXCEL_TRY]
        if not chosen:
            self.rep.log("  файл ещё не выбран — ищу подходящий по курсу и группе (скачиваю по очереди, пока не найду свою группу)")
        last_err = None
        for i, cand in enumerate(cands, 1):
            self.control.checkpoint()
            self.progress(f"Excel · файл {i} из {len(cands)}", cand["text"])
            data, name = self._excel_fetch(cand["url"], root, referer=page, link=cand)
            try:
                lessons, info = xs.parse_workbook(data, self.group)
            except xs.XlsxError as e:
                last_err = e
                if picked:
                    raise
                self.rep.log(f"  в «{cand['text']}» моей группы нет — пробую следующий", "debug")
                continue
            sig = link_sig(cand)
            self.excel_selected_url = cand["url"]
            fs = self._excel_commit(root, data, name, cand["url"], sig)
            if not picked:
                self.excel_out = {"mode": "site", "sig": sig, "name": name}
                self.rep.log(f"  нашёл: «{cand['text']}» ({' › '.join(cand.get('ctx', []))}) — запомню выбор")
            elif self.excel.get("sig") != sig:        # страницу перестроили (новый год/семестр) — запоминаем новое место
                self.excel_out = {"mode": "site", "sig": sig, "name": name}
            return lessons, info, name, fs
        raise last_err or xs.XlsxError("подходящий файл не нашёлся — выберите его вручную в окне «Расписание»")

    def _supplement_excel_session(self, a, b):
        if not self.excel_links_seen:
            return 0
        weeks = set(self.public_unconfirmed_weeks)
        form = group_slug(self.group).split("-")[-1]
        candidates = []
        for link in rank_excel(self.excel_links_seen, self.group, b):
            context = " ".join([link.get("col", ""), *link.get("ctx", []), link.get("text", "")])
            if not re.search(r"сесси|аттестац|экзамен|зач[её]т", context, re.I) or link["url"] == self.excel_selected_url:
                continue
            if form in ("o", "oz") and re.search(r"\bЗФО\b", context, re.I) and not re.search(r"\bО(?:З)?ФО\b", context, re.I):
                continue
            candidates.append(link)
        root = self.root / "excel"
        found, names, confirmed = [], [], set()
        candidates = candidates[:EXCEL_TRY]
        for i, link in enumerate(candidates, 1):
            self.control.checkpoint()
            self.progress(f"Таблицы сессии · файл {i} из {len(candidates)}", link["text"])
            try:
                data, name = self._excel_fetch(link["url"], root, referer=self.urls["excel"], link=link)
                lessons, _ = xs.parse_workbook(data, self.group)
            except (mo.Stopped, KeyboardInterrupt):
                raise
            except mo.NetworkDown:
                break
            except Exception:
                continue
            exams = [le for le in lessons if a.isoformat() <= le["date"] <= b.isoformat()
                     and kind_of(le["type"]) == "exam" and monday(date.fromisoformat(le["date"])) in weeks]
            if not exams:
                continue
            available = {monday(date.fromisoformat(le["date"])) for le in exams}
            found.extend(exams)
            names.append(name)
            confirmed.update(available)
            weeks.difference_update(available)
            if not weeks:
                break
        if found:
            self._store(SESSION_EXCEL_SRC, a, b, found, extra={"file": ", ".join(dict.fromkeys(names))}, weeks=confirmed)
            self.rep.log(f"  Дополнительно из таблиц сессии СевГУ: {len(found)} зачётов, экзаменов и консультаций")
        else:
            self.rep.log("  В отдельных таблицах сессии не удалось найти записи этой группы за пропущенные недели", "warn")
        return len(found)

    def _run_single(self, src, a, b):
        url = self._url(src)
        self.rep.log(f"  {url}")
        html_text, how = self.fetch(url)
        self.snapshot(src, f"{date.today():%Y-%m-%d}", url, html_text)
        lessons, _ = parse_lessons(html_text or "", src, a.year)
        if not lessons:
            if src not in SOURCES:
                raise mo.MoodleError("на странице не удалось распознать расписание")
            self.rep.log("  пары на странице не распознаны — сохранён снимок страницы «как на сайте» (папка «снимки»)", "warn")
        return [le for le in lessons if a.isoformat() <= le["date"] <= b.isoformat()]

    def _run_weekly(self, src, a, b, kind):
        tmpl = self.urls[src]
        week_mode = "{week}" in tmpl
        n0, mon0 = None, monday(date.today())
        if week_mode and src not in SOURCES:
            n0, mon0 = 1, academic_week1(a)
        elif week_mode:
            cur_tmpl = re.sub(r"([?&])week=\{week\}&?", r"\1", tmpl).rstrip("?&")   # тот же адрес без номера недели
            cur_url = cur_tmpl.replace("{group}", self.group)
            html0, _ = self.fetch(cur_url)
            ls0, info0 = parse_lessons(html0 or "", src)
            n0 = info0.get("week")
            if ls0:
                mon0 = monday(date.fromisoformat(min(le["date"] for le in ls0)))
            if n0 is None:
                n0 = (monday(date.today()) - monday(date(date.today().year if date.today().month >= 9 else date.today().year - 1, 9, 1))).days // 7 + 1
                self.rep.log(f"  номер текущей недели не найден на странице — считаю от 1 сентября: {n0}", "warn")
            self.rep.log(f"  текущая неделя: №{n0} (с {mon0:%d.%m})")
        out, empty_run = [], 0
        m = monday(a)
        while m <= b:
            self.control.checkpoint()
            week = n0 + (m - mon0).days // 7 if week_mode else None
            if week is not None and week < 1:
                m += timedelta(days=7)
                continue
            url = self._url(src, week, m)
            html_text, how = self.fetch(url)
            lessons, info = parse_lessons(html_text or "", src, m.year)
            if lessons and week_mode and src in SOURCES:   # у зеркала возможна другая нумерация
                got = monday(date.fromisoformat(min(le["date"] for le in lessons)))
                if got != m:
                    shift = (m - got).days // 7
                    self.rep.log(f"  нумерация недель сместилась на {shift} — поправляю", "warn")
                    n0 += shift
                    url = self._url(src, week + shift, m)
                    html_text, how = self.fetch(url)
                    lessons, info = parse_lessons(html_text or "", src, m.year)
            label = f"{m:%Y-%m-%d}" + (f"_неделя_{week}" if week is not None else "")
            self.snapshot(src, label, url, html_text)
            if src not in SOURCES:
                if self.checked_weeks is None:
                    self.checked_weeks = set()
                if lessons and all(m.isoformat() <= le["date"] <= (m + timedelta(days=6)).isoformat() for le in lessons):
                    self.checked_weeks.add(m)
                else:
                    lessons = []
            wk = [le for le in lessons if a.isoformat() <= le["date"] <= b.isoformat()]
            self.rep.log(f"  неделя {m:%d.%m}–{m + timedelta(days=6):%d.%m}: пар {len(wk)}")
            out += wk
            empty_run = 0 if wk else empty_run + 1
            if src in SOURCES and kind == "semester" and empty_run >= 3 and out:
                self.rep.log("  три недели подряд без пар — похоже, семестр закончился")
                break
            m += timedelta(days=7)
        if src not in SOURCES and not self.checked_weeks:
            raise mo.MoodleError("на странице не удалось подтвердить расписание за выбранные недели")
        return out


    # ── schedule.sevsu.ru: JSON по неделям, как берёт его сам сайт ──
    def _run_sevsu(self, a, b, kind):
        page_url = self._url("schedule")
        self.rep.log(f"  {page_url}")
        c = self.client(page_url)
        r = c.request("GET", page_url, kind="page", headers=FRESH_SCHEDULE)
        if r.status_code == 404:
            raise GroupNotFound(f"группы «{group_name(self.group) or self.group}» нет на сайте schedule.sevsu.ru — проверьте написание "
                                f"или выберите группу из списка СевГУ")
        t = c._text(r) if r.status_code < 400 else ""
        name = re.search(r"\bgroup\s*:\s*['\"]([^'\"]+)['\"]", t)
        if not name:
            self.rep.log("  страница группы без данных для запроса — читаю саму страницу (через браузер)", "warn")
            def read(_):
                html, _ = self.fetch(page_url)
                ls, _ = parse_lessons(html or "", "schedule", a.year)
                return (html, ls) if ls else None
            answer = self._confirmed_schedule(read)
            if answer is None:
                raise mo.MoodleError("на странице группы не удалось подтвердить расписание за выбранный период")
            html, lessons = answer
            lessons = [le for le in lessons if a.isoformat() <= le["date"] <= b.isoformat()]
            if not lessons:
                raise mo.MoodleError("на странице группы нет подтверждённых занятий за выбранный период")
            self.checked_weeks = {monday(date.fromisoformat(le["date"])) for le in lessons}
            self.snapshot("schedule", f"{date.today():%Y-%m-%d}", page_url, html)
            return lessons
        name = name.group(1)
        if not same_group(name, self.group):
            raise mo.MoodleError("сайт открыл страницу другой группы")
        ym = re.search(r"PERIOD_START_YEAR\s*=\s*(\d{4})", t)
        sm = re.search(r"SCHEDULE_SECTION\s*=\s*(\d+)", t)
        section = int(sm.group(1)) if sm else 0
        w1 = academic_week1(start_year=int(ym.group(1)) if ym else None)
        self.site_info.update(group_name=name, week1=w1.isoformat())
        published_weeks = set()
        dm = re.search(r"\bdepartment\s*:\s*['\"](\d+)['\"]", t)
        if dm:   # опубликованные недели: пустой ответ за пределами списка не подтверждает отмену
            try:
                gs = fetch_groups(c, dm.group(1), section)
                cache = load_groups_cache()
                cache["groups"][dm.group(1)] = gs
                cache["current"] = cache.get("current") or dm.group(1)
                save_groups_cache(cache)
                me = next((g for g in gs if g["slug"] == self.group or g["name"] == name), None)
                if me and me.get("weeks"):
                    published_weeks = {int(w) for w in me["weeks"]}
                    last_wk = max(published_weeks)
                    until = w1 + timedelta(days=7 * last_wk - 1)
                    self.site_info.update(published_week=last_wk, published_until=until.isoformat())
            except (mo.NetworkDown, mo.Stopped):
                raise
            except Exception:
                pass
        try:   # список потоков (учебных групп по выбору) — для фильтра «мои потоки» в офлайн-расписании
            rs = c.request("GET", f"{SEVSU_BASE}/api/subgroups?" + urlencode({"v": SEVSU_API_V, "group": name}),
                           kind="ajax", referer=page_url)
            sub = json.loads(c._text(rs))
            if sub.get("ok"):
                streams = [{"code": g, "lesson": x.get("lesson", "")} for x in sub.get("subgroups", [])
                           for g in x.get("subgroups", [])]
                mo.write_text_atomic(self.root / "data" / "streams.json", json.dumps(streams, ensure_ascii=False, indent=1))
        except (mo.NetworkDown, mo.Stopped):
            raise
        except Exception:
            pass
        out, pdf_weeks = [], []
        self.checked_weeks = set()
        stored_group = saved_group(self.root)
        snapshot_dir = self.root / "снимки" / "schedule"
        m = monday(a)
        while m <= b:
            self.control.checkpoint()
            week = (m - w1).days // 7 + 1
            if not 1 <= week <= 52:
                m += timedelta(days=7)
                continue
            self.progress(f"Расписание группы · неделя {week}", f"Сверяю данные за {m:%d.%m}–{m + timedelta(days=6):%d.%m}")
            url = f"{SEVSU_BASE}/api/schedule?" + urlencode({"v": SEVSU_API_V, "section": section, "group": name, "week": week})
            snapshot = snapshot_dir / f"{m:%Y-%m-%d}_неделя_{week}.json"
            previous_revision = None
            try:
                with mo.fopen(snapshot, "r", encoding="utf-8") as f:
                    old = json.load(f)
                old_group = old.get("_verified_group") or stored_group
                if old_group and same_group(old_group, self.group):
                    previous_revision = (_schedule_revision(old.get("last_update"))
                                         or _schedule_revision(old.get("_verified_revision")))
            except (OSError, ValueError, AttributeError):
                pass
            answer = self._fetch_sevsu_week(c, url, page_url, m, not published_weeks or week in published_weeks,
                                           previous_revision)
            if answer is None:
                self.public_unconfirmed_weeks.add(m)
                self.rep.log(f"  неделя {week} ({m:%d.%m}): {self.week_check_reason}", "warn")
                m += timedelta(days=7)
                continue
            d, ls = answer
            self.checked_weeks.add(m)
            if ls and week > self.site_info.get("published_week", 0):
                self.site_info.update(published_week=week, published_until=(m + timedelta(days=6)).isoformat())
            if d.get("last_update"):
                self.site_info["changed"] = _fmt_iso_msk(d["last_update"])
            d["_verified_group"] = self.group
            d.pop("_verified_revision", None)
            if previous_revision is not None and _schedule_revision(d.get("last_update")) is None:
                d["_verified_revision"] = previous_revision.isoformat()
            mo.fmkdir(snapshot_dir)
            mo.write_text_atomic(snapshot, json.dumps(d, ensure_ascii=False, indent=1))
            wk = [le for le in ls if a.isoformat() <= le["date"] <= b.isoformat()]
            self.rep.log(f"  неделя {week} ({m:%d.%m}–{m + timedelta(days=6):%d.%m}): пар {len(wk)}")
            out += wk
            if len(pdf_weeks) < PDF_WEEKS_MAX:
                pdf_weeks.append((week, m))
            m += timedelta(days=7)
        if self.pdf and self.browser and pdf_weeks:
            self.public_pdfs = (page_url, pdf_weeks)
        if not self.checked_weeks:
            raise mo.MoodleError("сайт не подтвердил ни одну неделю повторной проверкой. Сохранённое расписание оставлено на месте")
        return out

    def _fetch_sevsu_week(self, client, url, referer, mon, confirmed_empty, previous_revision):
        first, last = mon.isoformat(), (mon + timedelta(days=6)).isoformat()
        reasons = []
        def read(_):
            r = client.request("GET", url, kind="ajax", referer=referer, headers=FRESH_SCHEDULE)
            self.stats["pages"] += 1
            try:
                data = json.loads(client._text(r))
                rows = data.get("schedule")
                if r.status_code >= 400 or not data.get("ok") or not isinstance(rows, list):
                    reasons.append(f"HTTP {r.status_code}" if r.status_code >= 400 else "API не вернуло список занятий")
                    return None
                group = data.get("group_name") or data.get("group")
                if isinstance(group, str) and not group.isdecimal() and not same_group(group, self.group):
                    reasons.append("ответ за другую группу")
                    return None
                revision = _schedule_revision(data.get("last_update"))
                if revision is not None and previous_revision is not None and revision < previous_revision:
                    reasons.append("ответ старее сохранённого")
                    return None
                lessons = [sevsu_lesson(row) for row in rows]
                dates = [date.fromisoformat(le["date"]).isoformat() for le in lessons]
            except (ValueError, TypeError, AttributeError, OverflowError):
                reasons.append(f"не удалось разобрать ответ (HTTP {r.status_code})")
                return None
            if not lessons and not confirmed_empty:
                reasons.append("пустой ответ, недели нет в списке опубликованных")
                return None
            if all(first <= d <= last for d in dates) and all(le["subject"] for le in lessons):
                return data, lessons
            reasons.append("даты вне запрошенной недели или неполные записи")
            return None
        answer = self._confirmed_schedule(read)
        self.week_check_reason = ", ".join(dict.fromkeys(reasons)) or "ответы сайта расходятся"
        return answer

    def _sevsu_pdfs(self, page_url, weeks):
        """Снимки «как на сайте» (PDF) — сайт сам переключает недели в выпадающем списке."""
        import cdp
        d = self.root / "снимки" / "schedule"
        self.progress("Снимки PDF", "Расписание уже сохранено. Открываю фоновый браузер", saved=True)
        try:
            with cdp.Browser(self.browser, timeout=12, direct=not self.use_system_proxy) as br:
                br.goto(page_url, settle=6)
                for i, (week, m) in enumerate(weeks, 1):
                    self.control.checkpoint()
                    self.progress(f"Снимки PDF · {i} из {len(weeks)}",
                                  f"Расписание уже сохранено. Снимок недели {m:%d.%m}")
                    if not br.try_eval(f"({cdp.JS_PICK})({int(week)})", "") or not br.wait_loaded(8):
                        self.rep.log(f"  PDF: неделя {week} на странице не открылась", "warn")
                        continue
                    br.settle(5)
                    if br.pdf(d / f"{m:%Y-%m-%d}_неделя_{week}.pdf"):
                        self.stats["snapshots"] += 1
                    else:
                        self.rep.log(f"  PDF: не удалось напечатать неделю {week}", "warn")
                        break
            self._browser_result(True)
        except (mo.Stopped, KeyboardInterrupt):
            raise
        except Exception as e:
            self.rep.log(f"  снимки PDF не получились ({mo.describe_error(e)}) — данные расписания сохранены", "warn")
            self._browser_result(False)

    # ── timetable.sevsu.ru: личное расписание под учётной записью СевГУ ──
    def _run_personal(self, a, b, kind):
        url = self._url("timetable")
        self.rep.log(f"  {url}")
        if not self.creds and not self.cookies:
            self.rep.log("  личному расписанию нужен вход в учётную запись СевГУ (логин и пароль как в Moodle). "
                         "Войдите в программе с галочкой «Запомнить» — и источник заработает. Пока пропускаю.", "warn")
            return None
        portal = el.Portal(url, self.rep, self.control, creds=self.creds, cookies=self.cookies,
                           use_system_proxy=self.use_system_proxy, page_delay=self.page_delay)
        portal.c.s.headers.update(FRESH_SCHEDULE)
        text, final = "", url
        try:
            r, text, soup = portal.get()
            final = r.url
            self.cookies_out = portal.cookies()
        except el.PortalError as e:
            if not self.browser or "вход не удался" in str(e):   # неверный пароль второй раз не вводим
                raise mo.MoodleError(f"личное расписание: {e}")
            self.rep.log(f"  обычный вход не прошёл ({e}) — пробую через фоновый браузер", "debug")
        w1 = academic_week1()
        out, need = [], []
        m = monday(a)
        while m <= b:
            need.append(((m - w1).days // 7 + 1, m))
            m += timedelta(days=7)
        self.checked_weeks = set()
        cur = monday(date.today())
        links = self._week_links(BeautifulSoup(text, mo.PARSER), final)
        for week, m in need:
            target = links.get(week) or (final if text and m == cur else "")
            if not target:
                continue
            self.progress(f"Личное расписание · неделя {week}", f"Сверяю данные за {m:%d.%m}–{m + timedelta(days=6):%d.%m}")
            def read(_):
                r2 = portal.c.request("GET", target, kind="page", referer=final, headers=FRESH_SCHEDULE)
                return self._personal_answer(portal.c._text(r2), m) if r2.status_code < 400 else None
            initial = self._personal_answer(text, m) if m == cur else None
            answer = self._confirmed_schedule(read, initial)
            if answer is None:
                continue
            t2, l2 = answer
            self.checked_weeks.add(m)
            out.extend(l2)
            self.snapshot("timetable", f"{m:%Y-%m-%d}_неделя_{week}", target, t2, pdf=False)
            self.rep.log(f"  неделя {week} ({m:%d.%m}): пар {len(l2)}")
        missing = [(w, m) for w, m in need if m not in self.checked_weeks]
        if missing and self.browser:
            self.progress("Личное расписание", "Открываю фоновый браузер для проверки недель")
            out.extend(self._personal_browser(url, missing, portal))
        self.personal_unconfirmed_weeks.update(m for _, m in missing if m not in self.checked_weeks)
        if not self.checked_weeks:
            self.snapshot("timetable", f"{date.today():%Y-%m-%d}", final, text, pdf=False)
            raise mo.MoodleError("личный сайт не подтвердил расписание за выбранные недели")
        return [le for le in out if a.isoformat() <= le["date"] <= b.isoformat()]

    def _personal_week(self, text, mon):
        try:
            lessons, info = parse_pairs(text, mon, self.group)
        except (ValueError, OverflowError):
            return None
        first, last = mon.isoformat(), (mon + timedelta(days=6)).isoformat()
        days = set(info["days"])
        if len(days) < 5 or not all(first <= day <= last for day in days):
            return None
        if days != {le["date"] for le in lessons} | set(info["empty_days"]):
            return None
        return lessons

    def _personal_answer(self, text, mon):
        lessons = self._personal_week(text, mon)
        return (text, lessons) if lessons is not None else None

    def _week_links(self, soup, page_url) -> dict:
        """Кнопки недель обычными ссылками: «7 8 9 … 21» с адресом вида ?week=N."""
        res = {}
        for a in soup.select("a[href]"):
            t = mo.clean_text(a.get_text())
            if re.fullmatch(r"\d{1,2}", t) and re.search(r"week|nedel|недел|\d", a["href"], re.I):
                res.setdefault(int(t), urljoin(page_url, a["href"]))
        return res

    def _personal_browser(self, url, weeks, portal):
        import cdp
        out, diag = [], []
        cookies = (portal.cookies() if portal else []) or self.cookies
        try:
            with cdp.open_authed(self.browser, url, self.creds, cookies, rep=self.rep, diag=diag,
                                 direct=not self.use_system_proxy) as br:
                self._browser_result(True)
                self.cookies_out = br.cookies()
                br.call("Network.setCacheDisabled", {"cacheDisabled": True}, session=True)
                html0 = br.html()
                for week, m in weeks:
                    self.progress(f"Личное расписание · неделя {week}", f"Перепроверяю страницу за {m:%d.%m}–{m + timedelta(days=6):%d.%m}")
                    def read(attempt):
                        if attempt:
                            self.control.sleep(random.uniform(*self.page_delay))
                            br.call("Page.reload", {"ignoreCache": True}, session=True)
                            if not br.wait_loaded(8):
                                return None
                            br.settle(4)
                        answer = self._personal_answer(br.html(), m)
                        if answer is not None:
                            return answer
                        if br.try_eval(f"({cdp.JS_PICK})({int(week)})", ""):
                            deadline = time.monotonic() + 6
                            while time.monotonic() < deadline:
                                self.control.checkpoint()
                                answer = self._personal_answer(br.html(), m)
                                if answer is not None:
                                    return answer
                                self.control.sleep(0.35)
                        return None
                    answer = self._confirmed_schedule(read, stop_if_unavailable=True)
                    if answer is None:
                        self.rep.log(f"  неделя {week}: сайт не показал полную неделю или повторные данные разошлись", "warn")
                        continue
                    h, ls = answer
                    self.checked_weeks.add(m)
                    label = f"{m:%Y-%m-%d}_неделя_{week}"
                    self.snapshot("timetable", label, br.url(), h, pdf=False)
                    if self.pdf:
                        br.pdf(self.root / "снимки" / "timetable" / f"{label}.pdf")
                    self.rep.log(f"  неделя {week} ({m:%d.%m}): пар {len(ls)}")
                    out.extend(ls)
                    self.control.sleep(random.uniform(*self.page_delay))
                if not out:
                    mo.fmkdir(mo.DATA_DIR)
                    mo.write_text_atomic(mo.DATA_DIR / "timetable_page.html", el._redact(html0))
                    mo.write_text_atomic(mo.DATA_DIR / "timetable_debug.txt", "\n".join(portal.diag + diag) + "\n")
                    self.rep.log("  пары не распознаны — сохранил страницу для разбора: "
                                 f"{mo.DATA_DIR / 'timetable_page.html'} (без паролей)", "warn")
        except cdp.CDPLoginError as e:
            raise mo.MoodleError(f"личное расписание: {e}")
        except cdp.CDPError as e:
            self._browser_result(False)
            self.rep.log(f"  фоновый браузер не справился: {e}", "warn")
        return out

    # ── хранение: данные копятся, свежий период заменяет старый ──
    def _store(self, src, a, b, lessons, extra=None, weeks=None):
        p = self.root / "data" / f"{src}.json"
        old = {}
        try:
            with mo.fopen(p, "r", encoding="utf-8") as f:
                old = json.load(f)
        except (OSError, ValueError):
            pass
        if (not isinstance(old, dict) or not same_group(str(old.get("group") or ""), self.group)
                or (src.startswith("custom_") and old.get("url") != self.urls[src])):
            old = {}
        spans = [(a, b)] if weeks is None else [(max(a, m), min(b, m + timedelta(days=6))) for m in weeks]
        updated = [(start.isoformat(), end.isoformat()) for start, end in spans if start <= end]
        keep = [le for le in old.get("lessons", []) if not any(start <= le["date"] <= end for start, end in updated)]
        covered = _merge_ranges(_covered_of(old) + updated)
        data = {"source": src, "group": self.group, "updated": datetime.now().strftime("%d.%m.%Y %H:%M"),
                "covered": [list(x) for x in covered],
                "lessons": sorted(keep + lessons, key=lambda x: (x["date"], x["start"])), **(extra or {})}
        mo.write_text_atomic(p, json.dumps(data, ensure_ascii=False, indent=1))

    def write_outputs(self) -> list:
        return build_outputs(self.root, self.group, self.site_info, self.own, catalog=self.catalog)


def saved_group(root: Path) -> str:
    """Чья группа лежит в папке расписания: код из data/*.json (официальный сайт первым), иначе название из meta.json."""
    root = Path(root)
    for src in SOURCE_ORDER + [IMPORT_SRC]:
        try:
            with mo.fopen(root / "data" / f"{src}.json", "r", encoding="utf-8") as f:
                g = json.load(f).get("group")
            if g:
                return resolve_group(str(g))
        except (OSError, ValueError, AttributeError):
            continue
    try:
        with mo.fopen(root / "data" / "meta.json", "r", encoding="utf-8") as f:
            g = json.load(f).get("group_name")
        return resolve_group(str(g)) if g else ""
    except (OSError, ValueError, AttributeError):
        return ""


def build_outputs(root: Path, group: str, site_info: dict | None = None, own: bool = True, catalog=None) -> list:
    """Из сохранённых по источникам данных (data/*.json) собирает итог: schedule.json, офлайн-страницу и .ics."""
    root = Path(root)
    catalog = SOURCES if catalog is None else catalog
    merged = load_merged(root, group, catalog=catalog)
    meta_p = root / "data" / "meta.json"
    try:
        with mo.fopen(meta_p, "r", encoding="utf-8") as f:
            site = json.load(f)
    except (OSError, ValueError):
        site = {}
    if not isinstance(site, dict) or not same_group(str(site.get("slug") or site.get("group_name") or ""), group):
        site = {}                           # сведения сайта о прежней группе (название, «выложено до») к новой не относятся
    site.update(site_info or {})
    site["slug"] = resolve_group(group)
    mo.write_text_atomic(meta_p, json.dumps(site, ensure_ascii=False))
    try:
        with mo.fopen(root / "data" / "streams.json", "r", encoding="utf-8") as f:
            streams = json.load(f)
    except (OSError, ValueError):
        streams = []
    meta = {"group": site.get("group_name") or group, "generated": datetime.now().strftime("%d.%m.%Y %H:%M"),
            "changed": site.get("changed", "") if "schedule" in catalog else "",
            "streams": streams if "schedule" in catalog else [],
            "published_until": site.get("published_until", "") if "schedule" in catalog else "", "own": bool(own),
            "sources": {**{k: v["title"] for k, v in catalog.items()}, IMPORT_SRC: "файл расписания от другого человека",
                        SESSION_EXCEL_SRC: "Таблица сессии СевГУ"},
            "short": {**{k: v["short"] for k, v in catalog.items()}, IMPORT_SRC: "Из файла", SESSION_EXCEL_SRC: "Excel (сессия)"},
            "sites": source_sites(group, catalog)}
    mo.write_text_atomic(root / "index.html", render_viewer(merged, meta))
    mo.write_text_atomic(root / "raspisanie.ics", render_ics(merged, group))
    mo.write_text_atomic(root / "schedule.json", json.dumps({"meta": meta, "lessons": merged}, ensure_ascii=False))
    return merged


def _covered_of(d: dict) -> list[tuple[str, str]]:
    """За какие даты источник уже отвечал (в старых файлах этого поля нет — берём от первой до последней пары)."""
    cov = d.get("covered")
    if cov:
        return [(x[0], x[1]) for x in cov if isinstance(x, (list, tuple)) and len(x) == 2]
    ds = [le["date"] for le in d.get("lessons", []) if le.get("date")]
    return [(min(ds), max(ds))] if ds else []


def _merge_ranges(rs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    out: list[list[str]] = []
    for a, b in sorted(rs):
        if out and a <= (date.fromisoformat(out[-1][1]) + timedelta(days=1)).isoformat():
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def load_merged(root: Path, group: str = "", catalog=None) -> list:
    """Пары из всех источников папки. group — чья это папка: файл источника, записанный для другой группы
    (осталось после смены своей группы), пропускается — иначе в расписании смешались бы две группы."""
    by_key = {}
    merged = []
    loaded = {}
    catalog = SOURCES if catalog is None else catalog
    order = [k for k in catalog if k != "excel"] + (["excel", SESSION_EXCEL_SRC] if "excel" in catalog else []) + [IMPORT_SRC]
    for src in order:
        try:
            with mo.fopen(root / "data" / f"{src}.json", "r", encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(d, dict) or (group and not same_group(str(d.get("group") or ""), group)):
            continue
        if src.startswith("custom_") and d.get("url") != catalog[src]["url"]:
            continue
        loaded[src] = d
    # Excel — «план на семестр»: там, где другие источники уже отвечали (даже «пар нет»), главнее они
    # (отмены и переносы есть только на сайте), а Excel заполняет остальные даты.
    covered = _merge_ranges([r for s_, d in loaded.items() if s_ in SOURCES and s_ != "excel" for r in _covered_of(d)])

    def in_covered(day: str) -> bool:
        return any(a <= day <= b for a, b in covered)

    for src in order:
        for le in loaded.get(src, {}).get("lessons", []):
            slot = tuple(_lesson_text(le.get(field)) for field in ("date", "start", "subject", "subgroup", "stream"))
            candidates = by_key.setdefault(slot, [])
            key = _occurrence_key(le)
            match = next(((origins, row) for origins, row in candidates if _occurrence_key(row) == key), None)
            if match is None:
                # У разных источников аудитории и ФИО могут отличаться. Уточняем только
                # однозначное совпадение по типу, а отдельные записи одного источника сохраняем.
                matches = [(origins, row) for origins, row in candidates if src not in origins
                           and _lesson_text(row.get("type")) == _lesson_text(le.get("type"))]
                if len(matches) == 1:
                    match = matches[0]
            if match is not None:
                origins, ex = match
                origins.add(src)
                for fld in ("end", "type", "room", "address", "teacher", "subgroup", "stream", "pair"):
                    if fld == "address" and (_remote_room(ex) or
                            (_lesson_text(le.get("room")) and _lesson_text(ex.get("room")) != _lesson_text(le["room"]))):
                        continue
                    if not ex.get(fld) and le.get(fld):
                        ex[fld] = le[fld]
                ex["src"] = sorted(set(ex.get("src", [])) | set(le.get("src", [src])))
            elif src in ("excel", SESSION_EXCEL_SRC, IMPORT_SRC) and in_covered(le["date"]):
                continue
            else:
                row = dict(le, src=le.get("src", [src]))
                candidates.append(({src}, row))
                merged.append(row)
    for le in merged:
        le["kind"] = kind_of(le.get("type", ""))
    return sorted(merged, key=lambda x: (x["date"], x["start"], x.get("subgroup", "")))


# ════════════════════════════════════════════════════════════════════════════
#  ЭКСПОРТ: календарь .ics и офлайн-страница
# ════════════════════════════════════════════════════════════════════════════
def _ics_escape(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _ics_fold(line: str) -> str:
    raw = line.encode("utf-8")
    if len(raw) <= 74:
        return line
    out, cur = [], b""
    for ch in line:
        b = ch.encode("utf-8")
        if len(cur) + len(b) > 73:
            out.append(cur.decode("utf-8"))
            cur = b" " + b
        else:
            cur += b
    out.append(cur.decode("utf-8"))
    return "\r\n".join(out)


def render_ics(lessons: list, group: str) -> str:
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Moodle Offline//Расписание СевГУ//RU", "CALSCALE:GREGORIAN",
             f"X-WR-CALNAME:Расписание {group}", "X-WR-TIMEZONE:Europe/Moscow"]
    seen, event_ids = set(), set()
    for le in lessons:
        key = _occurrence_key(le)
        if key in seen:
            continue
        try:
            d = date.fromisoformat(le["date"])
            h1, m1 = map(int, le["start"].split(":"))
            st = datetime(d.year, d.month, d.day, h1, m1, tzinfo=MSK)
            if le.get("end"):
                h2, m2 = map(int, le["end"].split(":"))
                en = datetime(d.year, d.month, d.day, h2, m2, tzinfo=MSK)
            else:
                en = st + timedelta(minutes=90)
        except (ValueError, KeyError):
            continue
        title = le["subject"] + (f" ({le['type']})" if le.get("type") else "")
        if le.get("subgroup"):
            title += f" · подгр. {le['subgroup']}"
        desc = "\n".join(x for x in (le.get("teacher"), le.get("note")) if x)
        loc = " · ".join(x for x in (le.get("room"), "" if _remote_room(le) else le.get("address")) if x)
        seen.add(key)
        identity = lesson_key(le)
        if identity in event_ids:
            identity = json.dumps(key, ensure_ascii=False)
        event_ids.add(identity)
        uid = hashlib.sha1(identity.encode()).hexdigest()[:20] + "@moodle-offline"
        lines += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{now}",
                  f"DTSTART:{st.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}", f"DTEND:{en.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}",
                  _ics_fold("SUMMARY:" + _ics_escape(title))]
        if loc:
            lines.append(_ics_fold("LOCATION:" + _ics_escape(loc)))
        if desc:
            lines.append(_ics_fold("DESCRIPTION:" + _ics_escape(desc)))
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def viewer_id() -> str:
    """Короткий отпечаток текущего вида страницы: меняется, когда меняется сам просмотрщик."""
    return hashlib.sha1(VIEWER_HTML.encode("utf-8")).hexdigest()[:10]


def render_viewer(lessons: list, meta: dict) -> str:
    occurrences = {}
    rows = []
    for lesson in lessons:
        key = _occurrence_key(lesson)
        row = dict(lesson, occurrence=occurrences.setdefault(key, len(occurrences)))
        if _remote_room(lesson):
            row["address"] = ""
        rows.append(row)
    data = json.dumps({"meta": meta, "lessons": rows}, ensure_ascii=False).replace("</", "<\\/")
    return (VIEWER_HTML.replace("__VID__", viewer_id()).replace("__DATA__", data)
            .replace("__GROUP__", htmllib.escape(meta.get("group", ""))))


def refresh_viewer(root: Path) -> bool:
    """Если сохранённая «Расписание/index.html» собрана старым просмотрщиком — собрать заново из schedule.json.
    Обновляет также экспорт календаря из кеша. В сеть не ходит. True — страница пересоздана."""
    idx, sj = Path(root) / "index.html", Path(root) / "schedule.json"
    if not sj.exists():
        return False
    try:
        with mo.fopen(idx, "r", encoding="utf-8") as f:
            if f"<!--viewer:{viewer_id()}-->" in f.read(400):
                return False
    except OSError:
        pass                                  # страницы нет — соберём
    try:
        with mo.fopen(sj, "r", encoding="utf-8") as f:
            d = json.load(f)
        lessons, meta = d.get("lessons", []), d.get("meta", {})
        html = render_viewer(lessons, meta)
        group = saved_group(root) or str(meta.get("group") or "")
        mo.write_text_atomic(Path(root) / "raspisanie.ics", render_ics(lessons, group))
        mo.write_text_atomic(idx, html)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return True


VIEWER_HTML = r"""<!DOCTYPE html>
<!--viewer:__VID__-->
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Расписание __GROUP__</title>
<style>
:root{--accent:#2f6fde;--bg:#f3f5f8;--card:#fff;--line:rgba(16,24,40,.09);--text:#16181d;--muted:#5d6675;--faint:#8a93a3;
--lecture:#2f6fde;--practice:#0f9d8a;--lab:#e8710a;--exam:#d93a3a;--other:#7c4dff;--sc:1;color-scheme:light}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#17191d;--card:#22252b;--line:rgba(255,255,255,.08);--text:#e9ebef;--muted:#a3abb8;--faint:#7d8594;color-scheme:dark}}
:root[data-theme=dark]{--bg:#17191d;--card:#22252b;--line:rgba(255,255,255,.08);--text:#e9ebef;--muted:#a3abb8;--faint:#7d8594;color-scheme:dark}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
[hidden]{display:none!important}
html{font-size:14px;-webkit-text-size-adjust:100%;touch-action:pan-x pan-y}   /* pan-x pan-y: браузер не увеличивает страницу щипком — щипок меняет масштаб расписания (ниже) */
/* масштаб — только у содержимого: верхняя панель остаётся прежней и не отнимает место у списка (раньше вместе с текстом росла и она) */
main,footer{zoom:var(--sc)}
#mainScroll{overflow-x:auto}
html[data-wide-grid] main{min-width:var(--grid-width)}
html[data-week-overview] main{width:var(--week-width,720px);max-width:none;zoom:var(--week-fit,1)}
html[data-week-overview] footer{display:none}
html[data-week-overview] .days .les{padding-block:3px}
html[data-week-overview] .days .les .m{margin-top:0}
html[data-week-overview] .les.past{opacity:.85}
html[data-week-overview] .les{cursor:pointer}
@supports not (zoom:1){html{font-size:calc(14px * var(--sc))}}
html,body{max-width:100%;overflow-x:clip;overflow-anchor:none}
body{margin:0;font:1rem/1.45 "Segoe UI Variable Text","Segoe UI",system-ui,Roboto,Arial,sans-serif;background:var(--bg);color:var(--text)}
button,input,select{font:inherit;color:inherit}
button{-webkit-appearance:none;appearance:none}
.muted{color:var(--muted);font-size:.9rem}
/* верхняя панель: на телефоне прилипает к верху окна и занимает мало места */
.bar{position:sticky;top:0;z-index:6;background:var(--bg);border-bottom:1px solid var(--line);padding:6px 8px 5px}
.r{display:flex;align-items:center;gap:4px;min-width:0}.r+.r{margin-top:6px}
h1{display:none;font-size:1.3rem;margin:0;white-space:nowrap}
h1 .other{font-size:.7em;font-weight:500;color:var(--muted)}
.seg{display:flex;flex:1;min-width:0;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:3px;gap:2px}
.seg button{flex:1;min-width:0;border:0;background:transparent;padding:0 3px;min-height:36px;border-radius:9px;cursor:pointer;color:var(--muted);font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.seg button.on{background:var(--accent);color:#fff}
.ib{position:relative;width:44px;height:44px;flex:none;display:grid;place-items:center;border-radius:12px;border:1px solid var(--line);background:var(--card);cursor:pointer;color:var(--text)}
.ib:active,.btn:active{transform:scale(.97)}
.fdot{position:absolute;top:7px;right:7px;width:9px;height:9px;border-radius:50%;background:var(--accent);border:2px solid var(--card)}
.ib[aria-expanded=true]{border-color:var(--accent);color:var(--accent)}
.ttl{flex:1;min-width:0;height:40px;padding:0 4px;border:0;border-radius:10px;background:transparent;color:var(--text);text-align:center;line-height:1.2;overflow:hidden;cursor:pointer}
.ttl:disabled{color:var(--text);cursor:default}
.ttl:not(:disabled):active,.ttl[aria-expanded=true]{background:var(--card)}
.ttl b{display:flex;align-items:center;justify-content:center;gap:5px;font-size:1.08rem}
.ttl b span{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.ttl:not(:disabled) b::after{content:"";flex:none;border:4px solid transparent;border-top-color:var(--muted);border-bottom-width:0}
.ttl small{display:block;color:var(--muted);font-size:.82rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.btn{height:44px;padding:0 14px;border-radius:12px;border:1px solid var(--line);background:var(--card);cursor:pointer;white-space:nowrap;font-weight:600}
.btn:hover,.ib:hover{border-color:var(--accent)}
.btn.sm{height:36px;padding:0 12px;font-weight:500}
.ib.on,.btn.at{color:var(--accent)}.btn.at{border-color:color-mix(in srgb,var(--accent) 55%,var(--line))}
/* значок «Сегодня»: календарик с числом; на широком экране вместо него слово */
.tw-ic{display:grid;place-items:center;width:22px;height:21px;border:2px solid currentColor;border-top-width:5px;border-radius:5px;font-size:.72rem;line-height:1;font-weight:800}
.aa{font-weight:800;font-size:1.02rem;line-height:1;letter-spacing:-.02em}.aa small{font-size:.74em;font-weight:800}
/* всплывающие окошки под верхней строкой: выбор вида (нажатие на дату) и размер текста */
.pop{position:absolute;top:50px;z-index:8;background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:0 10px 30px rgba(0,0,0,.3);padding:6px}
#vmenu{left:8px;min-width:190px}
#vmenu button{display:flex;align-items:center;justify-content:space-between;gap:16px;width:100%;min-height:44px;padding:0 12px;border:0;background:transparent;border-radius:9px;text-align:left;font-weight:600;cursor:pointer}
#vmenu button.on{color:var(--accent);background:color-mix(in srgb,var(--accent) 10%,transparent)}
#vmenu button.on::after{content:"✓"}
#zpop{right:8px;width:min(310px,calc(100% - 16px));padding:8px 12px 12px}
.zc{display:flex;align-items:center;gap:6px}.zc .ib{width:40px;height:40px}.zc .ib:first-child .aa{font-size:.82rem}.zc .ib:last-child .aa{font-size:1.3rem}
.zr{flex:1;min-width:0;height:36px;margin:0;accent-color:var(--accent)}
.zl{display:flex;align-items:center;justify-content:space-between;gap:8px;margin-top:2px}.zv{font-weight:700;font-variant-numeric:tabular-nums}
#zsheet{display:flex;flex-wrap:wrap;align-items:center;gap:2px 10px;max-width:380px}#zsheet .zc{flex:1 1 210px}#zsheet .zl{flex:none;margin:0;gap:10px}
html.wide #zsheet{max-width:none}
.cl{margin-top:10px;padding-top:8px;border-top:1px solid var(--line)}.cl>span{display:block;font-size:.88rem;color:var(--muted);margin-bottom:6px}
.colseg{display:flex}.colseg button{flex:1 1 0;min-width:0;padding:0 6px}html.wide #zsheet .zc{flex:0 0 220px}html.wide .zc .ib{width:34px;height:34px}
/* полоска недели (режим «День») */
.strip{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:3px;margin-top:6px}
.sd{display:flex;flex-direction:column;align-items:center;gap:1px;min-height:56px;padding:4px 0 5px;border-radius:12px;border:1px solid transparent;background:transparent;color:var(--text);cursor:pointer}
.sd .w{font-size:.8rem;color:var(--muted)}.sd .n{font-size:1.12rem;font-weight:700;line-height:1.2}
.sd .dt{display:flex;gap:2px;height:6px;align-items:center}.sd .dt i{width:5px;height:5px;border-radius:50%;display:block}
.sd.free .n{opacity:.5}
.sd.today:not(.sel){border-color:color-mix(in srgb,var(--accent) 55%,transparent)}.sd.today:not(.sel) .n{color:var(--accent)}
.sd.sel{background:var(--accent);color:#fff}.sd.sel .w{color:rgba(255,255,255,.88)}.sd.sel .dt i{box-shadow:0 0 0 1px rgba(255,255,255,.8)}
/* фильтры */
.fpanel{display:none;max-height:58vh;overflow:auto;padding:4px 0 8px}
.fpanel.open{display:block}
.fhead,.fscrim{display:none}
/* узкий экран: настройки — нижний лист поверх расписания, а не вставка в верхнюю панель (она раздвигала панель и съедала экран) */
html:not(.wide) .fscrim.open{display:block;position:fixed;inset:0;z-index:19;background:rgba(0,0,0,.42)}
html:not(.wide) .fpanel.open{display:block;position:fixed;left:0;right:0;bottom:0;z-index:20;max-height:84vh;max-height:84dvh;overflow:auto;overscroll-behavior:contain;
  background:var(--bg);border-top:1px solid var(--line);border-radius:18px 18px 0 0;padding:0 14px calc(18px + env(safe-area-inset-bottom));box-shadow:0 -12px 40px rgba(0,0,0,.35)}
html:not(.wide) .fpanel.open .fhead{display:flex;align-items:center;justify-content:space-between;position:sticky;top:0;z-index:1;background:var(--bg);padding:12px 0 6px;font-size:1.05rem}
html:not(.wide) .fpanel.open .fg:first-of-type{margin-top:4px}
/* узкий экран (телефон): панель — одна неподвижная строка «‹ дата ▾ › · сегодня · Аа · фильтры»; вид (день/неделя/месяц/список) выбирается нажатием на дату.
   Раньше верхняя строка уезжала при прокрутке и возвращалась в самом верху — панель «прыгала» (теперь она всегда одной высоты) */
html:not(.wide) .r1{display:none}html:not(.wide) .r2{margin-top:0}
html:not(.wide) .bar .ib{width:38px;height:40px}html:not(.wide) #prev,html:not(.wide) #next{width:34px}
html:not(.wide) #tw{width:38px;height:40px;padding:0;display:grid;place-items:center}
html:not(.wide) .tw-tx{display:none}
html:not(.wide) .fdot{top:6px;right:6px}
html:not(.wide) .strip{gap:2px;margin-top:5px}
html:not(.wide) .sd{min-height:50px;padding:3px 0 4px}
html:not(.wide) main{padding-top:8px}
.fg{margin-top:10px}.fg>label{display:block;font-size:.82rem;color:var(--muted);margin-bottom:4px}
.fg .seg{flex:none;width:100%}
input[type=search]{height:44px;width:100%;border-radius:12px;border:1px solid var(--line);background:var(--card);padding:0 12px;min-width:0}
.chips{display:flex;gap:6px;flex-wrap:wrap}.chip{border:1px solid var(--line);background:var(--card);border-radius:999px;padding:7px 12px;cursor:pointer;font-size:.9rem;display:flex;align-items:center;gap:6px}
.chip i{width:9px;height:9px;border-radius:50%;display:inline-block}.chip.off{opacity:.45}
details.streams{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:8px 12px;font-size:.92rem;margin-top:10px}
html.wide details.streams{margin-top:0}
details.streams summary{cursor:pointer;color:var(--muted);min-height:28px;display:flex;align-items:center}
details.streams .box{padding:8px 0;display:grid;gap:8px;max-width:520px}
details.streams label{display:flex;gap:8px;align-items:flex-start}details.streams label small{color:var(--muted)}
details.streams .seg{flex:none;width:100%}
/* содержимое */
main{padding:10px 12px 28px;max-width:1200px;margin:auto}
main.go-1{animation:inR .18s ease-out}main.go--1{animation:inL .18s ease-out}
@keyframes inR{from{opacity:.2;transform:translateX(26px)}}@keyframes inL{from{opacity:.2;transform:translateX(-26px)}}
@media (prefers-reduced-motion:reduce){main.go-1,main.go--1{animation:none}}
.now{background:color-mix(in srgb,var(--accent) 12%,var(--card));border:1px solid color-mix(in srgb,var(--accent) 35%,transparent);border-radius:12px;padding:8px 12px;margin-bottom:10px;font-size:.93rem;line-height:1.4}
.days{display:grid;gap:10px;grid-template-columns:repeat(auto-fill,minmax(min(100%,340px),1fr));align-items:start}
.day{background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.day h3{margin:0;padding:10px 12px;font-size:1rem;display:flex;justify-content:space-between;gap:8px;align-items:baseline;border-bottom:1px solid var(--line);cursor:pointer}
.day h3 .muted{white-space:nowrap}
.day.today{outline:2px solid var(--accent);outline-offset:-1px}.day.empty{opacity:.65}
.day.one{max-width:760px}
.ws{display:none}
/* колонки (настройка «Колонки»): число колонок у недели и списка; при 2–4 карточка дня и пара — компактные, как недельная сетка на сайте */
html[data-cols="1"] .days{grid-template-columns:minmax(0,1fr)}
html[data-cols="2"] .days{grid-template-columns:repeat(2,minmax(0,1fr))}
html[data-cols="3"] .days{grid-template-columns:repeat(3,minmax(0,1fr))}
html[data-cols="4"] .days{grid-template-columns:repeat(4,minmax(0,1fr))}
html[data-cols="2"]{--cf:1;--cg:8px;--cm:10px;--lp:7px 8px 7px 11px}
html[data-cols="3"]{--cf:.92;--cg:6px;--cm:8px;--lp:6px 6px 6px 10px}
html[data-cols="4"]{--cf:.84;--cg:5px;--cm:6px;--lp:6px 5px 6px 9px}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days{gap:var(--cg)}
html:not(.wide):is([data-cols="2"],[data-cols="3"],[data-cols="4"]) .days{margin-inline:calc(var(--cm) - 12px)}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .day h3{padding:7px 9px;gap:6px;font-size:calc(.9rem * var(--cf))}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .wl{display:none}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .ws{display:inline}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les{grid-template-columns:minmax(0,1fr);gap:0;padding:var(--lp);overflow-wrap:break-word;hyphens:auto;hyphenate-limit-chars:6 3 2}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les::before{top:6px;bottom:6px;width:3px}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les .t{display:flex;flex-wrap:wrap;align-items:baseline;gap:0 3px;margin-bottom:1px}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les .t b{display:inline;font-size:calc(.84rem * var(--cf))}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les .t span{font-size:calc(.76rem * var(--cf))}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les .t span::before{content:"– "}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les .s{font-size:calc(.88rem * var(--cf));line-height:1.22;overflow-wrap:break-word}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les .m{font-size:calc(.76rem * var(--cf));line-height:1.25;margin-top:1px;overflow-wrap:break-word}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les .ad{display:none}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .les .tg{margin-top:3px;gap:3px}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days :is(.tag,.sg,.st,.live){font-size:calc(.7rem * var(--cf));line-height:1.35;padding:0 5px}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days :is(.tag,.sg){white-space:nowrap}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .st{max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
:where(html[data-cols="3"],html[data-cols="4"]) .days .st{display:none}
:where(html[data-cols="3"],html[data-cols="4"]) .days .day h3{flex-direction:column;align-items:flex-start;gap:0}
:where(html[data-cols="3"],html[data-cols="4"]) .days .day h3 .muted{font-size:.78rem}
:where(html[data-cols="2"],html[data-cols="3"],html[data-cols="4"]) .days .day h3 .ws{white-space:nowrap}
.les{display:grid;grid-template-columns:3.4rem minmax(0,1fr);gap:10px;padding:11px 12px 11px 14px;border-top:1px solid var(--line);position:relative}
.les:first-of-type{border-top:0}
.les::before{content:"";position:absolute;left:0;top:9px;bottom:9px;width:4px;border-radius:0 4px 4px 0;background:var(--kc,var(--other))}
.les .t{font-variant-numeric:tabular-nums;line-height:1.25}.les .t b{display:block;font-size:1.05rem}.les .t span{color:var(--muted);font-size:.88rem}
.les .s{font-weight:650;font-size:1.04rem;line-height:1.3;overflow-wrap:anywhere}
.les .tg{display:flex;flex-wrap:wrap;gap:5px;margin-top:4px;align-items:center}
.les .m{color:var(--muted);font-size:.92rem;margin-top:3px;overflow-wrap:anywhere}.les .m.rm{color:var(--text)}.les .m.rm b{font-weight:650}
.les.past{opacity:.55}.les.on{background:color-mix(in srgb,var(--accent) 10%,transparent)}
.les.mine{background:color-mix(in srgb,var(--accent) 8%,transparent)}.les.dim{opacity:.4}
.tag{display:inline-block;font-size:.8rem;font-weight:700;color:#fff;border-radius:6px;padding:1px 8px;background:var(--kc,var(--other))}
/* вид: плотность и скрытие частей пары (окно «Вид» в приложении и панель настроек здесь) */
html[data-dens=roomy] .les{padding:16px 14px 16px 16px;gap:12px}html[data-dens=roomy] .les .m{margin-top:5px}html[data-dens=roomy] .les .tg{margin-top:6px}html[data-dens=roomy] .day h3{padding:14px 14px}
html[data-dens=dense] .les{padding:5px 10px 5px 12px;gap:8px}html[data-dens=dense] .les .m{margin-top:1px}html[data-dens=dense] .les .tg{margin-top:2px}html[data-dens=dense] .les::before{top:5px;bottom:5px}html[data-dens=dense] .day h3{padding:6px 12px}
html[data-stack-time] .les{grid-template-columns:minmax(0,1fr);gap:4px}
html[data-stack-time] .les .t{display:flex;flex-wrap:wrap;gap:0 6px;align-items:baseline}
html[data-stack-time] .les .te::before{content:"– "}
html[data-stack-time] .day h3{flex-wrap:wrap}
html.no-color .les::before{background:transparent}html.no-color .tag{background:var(--muted)}
html.hf-end .les .te{display:none}html.hf-type .les .tag{display:none}html.hf-room .les .m.rm{display:none}html.hf-teacher .les .m.tc{display:none}
html.hf-stream .les .st,html.hf-stream .les .sg{display:none}html.hf-note .les .m.nt{display:none}
.k-lecture{--kc:var(--lecture)}.k-practice{--kc:var(--practice)}.k-lab{--kc:var(--lab)}.k-exam{--kc:var(--exam)}.k-other{--kc:var(--other)}
.sg{font-size:.8rem;border:1px solid var(--line);border-radius:6px;padding:0 7px;color:var(--muted)}
.st{font-size:.8rem;background:color-mix(in srgb,var(--accent) 16%,transparent);color:var(--accent);border-radius:6px;padding:0 7px;font-weight:700}
.live{font-size:.8rem;font-weight:700;color:var(--accent);border:1px solid var(--accent);border-radius:6px;padding:0 7px}
.dayh{display:flex;justify-content:space-between;gap:8px;align-items:baseline;margin:14px 2px 8px;font-size:1.02rem}.dayh b{font-size:1.08rem}
.dayh:first-child{margin-top:2px}
.none{padding:18px 14px;color:var(--muted);text-align:center}.none .btn{margin-top:10px;max-width:100%;overflow:hidden;text-overflow:ellipsis}
.wide-btn{width:100%;margin-bottom:10px}
/* месяц */
.month{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px}.month .wd{font-size:.82rem;color:var(--muted);text-align:center;padding:2px 0}
.cell{min-width:0;overflow:hidden;min-height:3.7rem;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:5px 2px 4px;cursor:pointer;
  display:flex;flex-direction:column;align-items:center;gap:3px}
.cell .num{font-weight:700;font-size:.98rem;line-height:1.15;padding:1px 6px;border-radius:999px}
.cell .dots{display:flex;gap:2px;justify-content:center;line-height:0;height:6px}.cell .dots i{width:6px;height:6px;border-radius:50%;display:block}
.cell .cnt{font-size:.74rem;color:var(--muted);line-height:1}
.cell .its{display:none;width:100%;text-align:left}
.cell.other{opacity:.38}
.cell.today .num{background:var(--accent);color:#fff}
.cell.sel{border-color:var(--accent);box-shadow:0 0 0 2px color-mix(in srgb,var(--accent) 38%,transparent);background:color-mix(in srgb,var(--accent) 9%,var(--card))}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;margin:10px 2px 0;color:var(--muted);font-size:.85rem}.legend i{width:8px;height:8px;border-radius:50%;display:inline-block;margin-right:5px}
html.wide .cell{min-height:6.4rem;align-items:stretch;padding:6px;gap:0}html.wide .cell .dots,html.wide .cell .cnt{display:none}
html.wide .cell .its{display:block}html.wide .cell .num{align-self:flex-start;padding:0 6px}
.cell .it{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;border-left:3px solid var(--line);padding-left:4px;margin-top:3px;font-size:.82rem}
.empty-all{padding:60px 20px;text-align:center;color:var(--muted)}
footer{color:var(--faint);font-size:.85rem;text-align:center;padding:6px 16px 26px;line-height:1.5}
footer a{color:var(--faint)}
/* широкий экран (компьютер, планшет): фильтры всегда на виду, панель не прилипает */
html.wide .bar{position:static;display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;padding:14px 16px 8px}
html.wide .r{gap:8px}html.wide .tw-ic,html.wide #zbtn,html.wide .pop,html.wide .only-n{display:none}
html.wide .bar .r+.r{margin-top:0}
html.wide h1{display:block}
html.wide .r1{flex:0 1 auto}html.wide .r1 .seg{flex:none}
html.wide .r2{flex:0 1 460px}
html.wide .strip{flex:1 1 100%;max-width:640px;margin-top:0}
html.wide #fbtn{display:none}
html.wide .fpanel{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:flex-end;flex:1 1 100%;max-height:none;overflow:visible;padding:0}
html.wide .fg{margin-top:0}html.wide .fg .seg{width:auto}html.wide .seg button{flex:none;padding:0 14px}
html.wide input[type=search]{width:260px;height:38px}
html.wide main{padding:14px 16px 40px}
/* телефон боком: низкий экран — строка и полоска недели рядом, а не друг под другом */
@media (max-height:520px){
  .bar{display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px;padding:5px 10px}.bar .r+.r{margin-top:0}
  .r2{flex:1 1 360px}.strip{flex:1 1 300px;margin-top:0!important}
  .seg button{min-height:32px}
  .sd{flex-direction:row;justify-content:center;align-items:center;gap:6px;min-height:36px!important;padding:2px 0!important}
  .sd .dt{display:none}.sd .n{font-size:1.05rem}
  .fpanel{max-height:46vh}.pop{top:48px}
}
@media print{.bar{position:static}.btn,.ib,.seg,.chips,input,.strip,.fpanel,.pop{display:none!important}.day{break-inside:avoid}main,footer{zoom:1}}
</style></head><body>
<header class="bar" id="bar">
  <div class="r r1"><h1>Расписание __GROUP__<span id="other" class="other" hidden> · чужое</span></h1>
    <div class="seg" id="view"><button data-v="day">День</button><button data-v="week">Неделя</button><button data-v="overview">Вся неделя</button><button data-v="month">Месяц</button><button data-v="list">Список</button></div>
  </div>
  <div class="r r2">
    <button class="ib" id="prev" aria-label="Назад"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M15 18l-6-6 6-6"/></svg></button>
    <button class="ttl" id="ttl" aria-haspopup="true" aria-expanded="false"></button>
    <button class="ib" id="next" aria-label="Вперёд"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M9 18l6-6-6-6"/></svg></button>
    <button class="btn" id="tw" aria-label="Сегодня" title="Сегодня"><span class="tw-ic"><b id="twn"></b></span><span class="tw-tx">Сегодня</span></button>
    <button class="ib" id="zbtn" aria-label="Размер текста и колонки" aria-expanded="false" title="Размер текста и колонки"><span class="aa">A<small>A</small></span></button>
    <button class="ib" id="fbtn" aria-label="Фильтры и настройки" aria-expanded="false" title="Фильтры и настройки"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6h8M18 6h2M4 12h2M12 12h8M4 18h10M20 18h0"/><circle cx="15" cy="6" r="2.2"/><circle cx="9" cy="12" r="2.2"/><circle cx="17" cy="18" r="2.2"/></svg><span class="fdot" id="fdot" hidden></span></button>
  </div>
  <div class="pop" id="vmenu" hidden><button data-v="day">День</button><button data-v="week">Неделя</button><button data-v="overview">Вся неделя</button><button data-v="month">Месяц</button><button data-v="list">Список</button></div>
  <div class="pop" id="zpop" hidden></div>
  <div class="strip" id="strip" hidden></div>
  <div class="fscrim" id="fscrim"></div>
  <div class="fpanel" id="fpanel">
    <div class="fhead"><b>Фильтры и настройки</b><button class="ib" id="fclose" aria-label="Закрыть"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>
    <div class="fg" id="whoBox"><label>Показывать</label><div class="seg" id="who"><button data-w="me" title="Показывает расписание группы за недели, которых нет в личном расписании">Моё</button><button data-w="group">Вся группа</button></div></div>
    <div class="fg"><label>Подгруппа</label><div class="seg" id="sub"><button data-s="">Все</button><button data-s="1">1</button><button data-s="2">2</button></div></div>
    <details class="streams" id="streams"><summary>Потоки (по выбору)</summary><div class="box">
      <div class="seg" id="smode"><button data-m="off">Все</button><button data-m="mark">Выделять мои</button><button data-m="hide">Только мои</button></div>
      <div id="slist"></div><small class="muted">Отметьте потоки, в которые вы записаны (как «Фильтр учебных групп» на сайте).</small></div></details>
    <div class="fg"><label>Поиск (показывает все подходящие пары списком)</label><input type="search" id="q" placeholder="Предмет, преподаватель, аудитория"></div>
    <div class="fg"><label>Типы занятий (нажмите, чтобы скрыть)</label><div class="chips" id="kinds"></div></div>
    <div class="fg"><label>Размер текста<span class="only-n"> · на телефоне ещё щипком двумя пальцами</span></label><div class="zbox" id="zsheet"></div></div>
    <div class="fg"><label>Колонки в неделе и в списке</label><div class="seg colseg" id="csheet"></div></div>
    <div class="fg"><label>Плотность</label><div class="seg" id="dens"><button data-d="roomy">Свободно</button><button data-d="std">Обычно</button><button data-d="dense">Плотно</button></div></div>
    <div class="fg"><label>Что показывать в паре (нажмите, чтобы скрыть)</label><div class="chips" id="lfields"></div></div>
    <div class="fg" style="display:flex;flex-wrap:wrap;gap:8px"><button class="btn sm" onclick="print()">Печать / PDF</button><button class="btn sm" id="appset" hidden>Источники и обновление…</button></div>
  </div>
</header>
<div id="mainScroll"><main id="main"></main></div>
<footer id="foot"></footer>
<script id="data" type="application/json">__DATA__</script>
<script>
"use strict";
const $ = id => document.getElementById(id), root = document.documentElement;
const D = JSON.parse($("data").textContent), L = D.lessons, M = D.meta;
/* выбор подгруппы, потоков и т.п. запоминается отдельно для каждой группы (чужое расписание не должно получить ваши фильтры);
   вид и размер текста — общие. Старые сохранённые значения подхватывает только своё расписание. */
const NS = "rs:" + String(M.group || "") + ":", OWN = M.own !== false, SHARED = ["rs_view", "rs_scale", "rs_cols", "rs_dens", "rs_color", "rs_f_end", "rs_f_type", "rs_f_room", "rs_f_teacher", "rs_f_stream", "rs_f_note"];
const LS = {get(k, d) { try { const sh = SHARED.includes(k); let v = localStorage.getItem(sh ? k : NS + k); if (v === null && OWN && !sh) v = localStorage.getItem(k); return v === null ? d : v; } catch (e) { return d; } },
            set(k, v) { try { localStorage.setItem(SHARED.includes(k) ? k : NS + k, v); } catch (e) {} }};
L.sort((a, b) => (a.date + (a.start || "")).localeCompare(b.date + (b.start || "")));
const h = new URLSearchParams(location.hash.slice(1));
if (h.get("theme")) root.dataset.theme = h.get("theme");
if (h.get("accent")) root.style.setProperty("--accent", h.get("accent"));
const KIND = {lecture:"Лекция", practice:"Практика", lab:"Лаб.", exam:"Зачёт/экзамен", other:"Другое"};
/* короткие подписи для узких колонок: «Практика (ПЗ)» → «Практика», «Лабораторная (ЛЗ)» → «Лаб.», «Маслова Мария Александровна» → «Маслова М.А.» */
const TYPE_SHORT = {"лабораторная": "Лаб.", "лабораторная работа": "Лаб.", "консультация": "Консульт.", "зачёт/экзамен": "Зач./экз.", "дифференцированный зачёт": "Диф. зачёт", "диф. зачёт": "Диф. зачёт"};
const shortType = t => { const b = String(t).replace(/\s*\([^)]*\)/g, "").trim() || String(t), k = b.toLowerCase(); return TYPE_SHORT[k] || (b.length > 10 ? b.slice(0, 8) + "." : b); };
const shortName = s => String(s).split(/\s*[,;]\s*/).map(p => {
  const w = p.trim().split(/\s+/);
  if (w.length < 2 || /\./.test(w[1])) return p.trim();
  const ini = w.slice(1).filter(x => /^[A-Za-zА-Яа-яЁё]/.test(x)).map(x => x[0].toUpperCase() + ".").join("");
  return ini ? w[0] + " " + ini : p.trim();
}).join(", ");
const pair = (full, short) => `<span class="wl">${esc(full)}</span><span class="ws">${esc(short)}</span>`;
const WD = ["Понедельник","Вторник","Среда","Четверг","Пятница","Суббота","Воскресенье"], WDS = ["Пн","Вт","Ср","Чт","Пт","Сб","Вс"];
const MN = ["января","февраля","марта","апреля","мая","июня","июля","августа","сентября","октября","ноября","декабря"];
const MNS = ["янв","фев","мар","апр","мая","июн","июл","авг","сен","окт","ноя","дек"];
const MN1 = ["Январь","Февраль","Март","Апрель","Май","Июнь","Июль","Август","Сентябрь","Октябрь","Ноябрь","Декабрь"];
const plural = n => (n % 10 === 1 && n % 100 !== 11) ? "пара" : (n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 10 || n % 100 >= 20)) ? "пары" : "пар";
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const iso = d => `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,"0")}-${String(d.getDate()).padStart(2,"0")}`;
const parse = s => { const [y,m,d] = s.split("-").map(Number); return new Date(y, m-1, d); };
const mondayOf = d => { const x = new Date(d); x.setDate(x.getDate() - ((x.getDay() + 6) % 7)); x.setHours(0,0,0,0); return x; };
const add = (d, n) => { const x = new Date(d); x.setDate(x.getDate() + n); return x; };
const ru = s => s.split("-").reverse().join(".");
const VIEWS = ["day", "week", "overview", "month", "list"];
/* «Авто»: на узком экране (телефон) — день, на широком — неделя; выбранный вручную вид запоминается */
const WIDE = matchMedia("(min-width:720px) and (min-height:520px)");
const FIT_COLUMNS = matchMedia("(max-width:719px), (pointer:coarse) and (max-width:960px)");
let view = VIEWS.includes(h.get("view")) ? h.get("view") : (VIEWS.includes(LS.get("rs_view", "")) ? LS.get("rs_view", "") : "");
let sub = LS.get("rs_sub", ""), q = "", showPast = false, printing = false;
/* масштаб — любое число от 0,8 до 1,8 (раньше четыре готовых значения); старые 0,9 / 1 / 1,15 / 1,3 подходят */
const SC_MIN = 0.8, SC_MAX = 1.8, OVERVIEW_MAX = 4;
let overviewZoom = 1, weekFit = 1;
const goodScale = v => { const z = parseFloat(v); return isFinite(z) ? Math.min(SC_MAX, Math.max(SC_MIN, Math.round(z * 100) / 100)) : 1; };
let scale = goodScale(LS.get("rs_scale", "1"));
root.style.setProperty("--sc", scale);
/* «Вид»: плотность, цвет меток и какие поля показывать в паре. Те же ключи localStorage, что у приложения (там — окно «Вид»), так что выбор общий */
const LF = [["end", "Время окончания"], ["type", "Тип занятия"], ["room", "Аудитория"], ["teacher", "Преподаватель"], ["stream", "Поток и подгруппа"], ["note", "Примечания"], ["color", "Цвет меток"]];
const lfKey = f => f === "color" ? "rs_color" : "rs_f_" + f;
/* Указанное число колонок используется напрямую. На узком экране подстраивается только «Авто». */
const COLS = ["auto", "1", "2", "3", "4"], goodCols = v => COLS.includes(String(v)) ? String(v) : "auto";
function fittedCols(preferred, width, zoom, fit){
  if (preferred !== "auto" || !fit) return preferred;
  return width / zoom >= 306 ? "2" : "1";
}
let preferredCols = goodCols(LS.get("rs_cols", "auto"));
function applyLook(){
  preferredCols = goodCols(LS.get("rs_cols", "auto"));
  const d = LS.get("rs_dens", "std"); root.dataset.dens = ["roomy", "std", "dense"].includes(d) ? d : "std";
  LF.forEach(([f]) => root.classList.toggle(f === "color" ? "no-color" : "hf-" + f, LS.get(lfKey(f), "1") === "0"));
}
applyLook();
const weekOverview = () => !printing && !q && view === "overview";
const eff = () => printing ? "week" : q ? "list" : weekOverview() ? "week" : (view || (WIDE.matches ? "week" : "day"));
let kinds = new Set(JSON.parse(LS.get("rs_kinds", "[]")));
const hasMe = L.some(l => (l.src || []).includes("timetable")), hasGroup = L.some(l => (l.src || []).some(s => s !== "timetable"));
const weekKey = day => iso(mondayOf(parse(day)));
const personalWeeks = new Set(L.filter(l => (l.src || []).includes("timetable")).map(l => weekKey(l.date)));
let who = hasMe ? LS.get("rs_who", "me") : "group";
const streamList = [...new Map([...(M.streams || []).map(x => [x.code, x.lesson]), ...L.filter(l => l.stream).map(l => [l.stream, l.subject])]).entries()]
  .filter(([c]) => c).sort((a, b) => a[0].localeCompare(b[0]));
let mine = new Set(JSON.parse(LS.get("rs_streams", "[]"))), smode = LS.get("rs_smode", "off");
if (hasMe && !LS.get("rs_streams", "")) L.filter(l => l.stream && (l.src || []).includes("timetable")).forEach(l => mine.add(l.stream));
const today = new Date(); today.setHours(0,0,0,0);
const byDate = new Map(); L.forEach(l => { if (!byDate.has(l.date)) byDate.set(l.date, []); byDate.get(l.date).push(l); });
let cur = new Date(today);
if (L.length) { const f = parse(L[0].date), la = parse(L[L.length - 1].date); if (cur < f) cur = f; else if (cur > la) cur = la; }

/* ---- фильтры ---- */
const usesPersonal = l => who === "me" && personalWeeks.has(weekKey(l.date));
const srcOk = l => { const s = l.src || []; if (!hasMe || !hasGroup) return true;
  return usesPersonal(l) ? s.includes("timetable") : s.some(x => x !== "timetable"); };
const streamOk = l => !l.stream || smode !== "hide" || mine.has(l.stream) || usesPersonal(l);
const ok = l => srcOk(l) && streamOk(l) && (!sub || !l.subgroup || l.subgroup === sub) && !kinds.has(l.kind || "other") &&
  (!q || [l.subject, l.teacher, l.room, l.type, l.address, l.stream].join(" ").toLowerCase().includes(q));
function visibleLessons(rows){
  const cards = new Map();
  for (const lesson of rows) {
    if (!ok(lesson)) continue;
    const streams = cards.get(lesson.occurrence)?.streams;
    if (streams) {
      if (lesson.stream) streams.add(lesson.stream);
    } else {
      cards.set(lesson.occurrence, {...lesson, streams: new Set(lesson.stream ? [lesson.stream] : [])});
    }
  }
  return [...cards.values()];
}
const on = d => visibleLessons(byDate.get(d) || []);
const filtersActive = () => !!(sub || kinds.size || q || (streamList.length && smode !== "off"));

/* ---- разметка пары ---- */
let nowT = "";
function lessonHTML(l){
  const isToday = l.date === iso(today), past = parse(l.date) < today || (isToday && (l.end || l.start) <= nowT);
  const live = isToday && l.start <= nowT && (l.end || "23:59") > nowT;
  const streams = [...l.streams];
  const mark = streams.length && smode === "mark" ? (streams.some(s => mine.has(s)) ? " mine" : " dim") : "";
  const place = (l.room ? `<b>${esc(l.room)}</b>` : "") + (l.address ? `${l.room ? '<span class="ad"> · ' : '<span class="ad">'}${esc(l.address)}</span>` : "");
  return `<div class="les k-${l.kind || "other"}${past && !live ? " past" : ""}${live ? " on" : ""}${mark}">
    <div class="t"><b>${esc(l.start)}</b>${l.end ? `<span class="te">${esc(l.end)}</span>` : ""}</div>
    <div><div class="s">${esc(l.subject)}</div>
      <div class="tg">${live ? '<span class="live">идёт сейчас</span>' : ""}<span class="tag">${pair(l.type || KIND[l.kind] || KIND.other, shortType(l.type || KIND[l.kind] || KIND.other))}</span>${streams.map(s => `<span class="st">${esc(s)}</span>`).join("")}${l.subgroup ? `<span class="sg">подгр. ${esc(l.subgroup)}</span>` : ""}</div>
      ${place ? `<div class="m rm">${place}</div>` : ""}${l.teacher ? `<div class="m tc">${pair(l.teacher, shortName(l.teacher))}</div>` : ""}${l.note ? `<div class="m nt">${esc(l.note)}</div>` : ""}</div></div>`;
}
function dayCard(d, opts = {}){
  const id = iso(d), ls = on(id), head = opts.head === false ? "" :
    `<h3 data-open="${id}"><span><span class="wl">${WD[(d.getDay() + 6) % 7]}, ${d.getDate()} ${MN[d.getMonth()]}${opts.year ? " " + d.getFullYear() : ""}</span><span class="ws">${WDS[(d.getDay() + 6) % 7]}, ${d.getDate()} ${MNS[d.getMonth()]}${opts.year ? " " + d.getFullYear() : ""}</span></span><span class="muted">${ls.length ? ls.length + " " + plural(ls.length) : "нет пар"}</span></h3>`;
  return `<div class="day${id === iso(today) ? " today" : ""}${ls.length ? "" : " empty"}${opts.one ? " one" : ""}">${head}${ls.length ? ls.map(lessonHTML).join("") : (opts.none || "")}</div>`;
}
function nextAfter(id){ return L.find(l => l.date > id && ok(l)); }
function noneBlock(id){
  const n = nextAfter(id);
  return `<div class="none">Пар нет${n ? `<br><button class="btn" data-jump="${n.date}">Ближайшая: ${parse(n.date).getDate()} ${MN[parse(n.date).getMonth()]}, ${esc(n.start)}</button>` : ""}</div>`;
}
function nowBanner(onlyNext){
  const now = new Date(), t = now.toTimeString().slice(0,5), d = iso(now);
  const cur_ = L.find(l => l.date === d && ok(l) && l.start <= t && (l.end || "23:59") > t), next = L.find(l => (l.date > d || (l.date === d && l.start > t)) && ok(l));
  if ((!cur_ && !next) || (onlyNext && !next)) return "";
  return `<div class="now">${cur_ && !onlyNext ? `<b>Сейчас:</b> ${esc(cur_.subject)}${cur_.room ? ", " + esc(cur_.room) : ""} — до ${esc(cur_.end)}<br>` : ""}${next ? `<b>Следующая:</b> ${esc(next.subject)} — ${next.date === d ? "сегодня" : parse(next.date).getDate() + " " + MN[parse(next.date).getMonth()]} в ${esc(next.start)}${next.room ? ", " + esc(next.room) : ""}` : ""}</div>`;
}

/* ---- виды ---- */
function renderDay(){
  const id = iso(cur), ls = on(id);
  /* дата уже в шапке — здесь только сколько пар и во сколько начало и конец (без пар строки нет) */
  const head = ls.length ? `<div class="dayh"><span class="muted">${ls.length} ${plural(ls.length)} · ${esc(ls[0].start)}–${esc(ls[ls.length - 1].end || ls[ls.length - 1].start)}</span></div>` : "";
  return (id === iso(today) ? nowBanner(true) : "") + head + dayCard(cur, {head: false, one: true, none: noneBlock(id)});
}
function renderWeek(){
  const m = mondayOf(cur); let html = (iso(m) <= iso(today) && iso(today) <= iso(add(m, 6)) ? nowBanner() : "") + '<div class="days">', any = false;
  for (let i = 0; i < 7; i++) { const d = add(m, i), n = on(iso(d)).length; if (n) any = true; if (!n && i > 4 && !weekOverview()) continue; html += dayCard(d); }
  if (!any) { const n = nextAfter(iso(add(m, 6))); html += `<div class="none" style="grid-column:1/-1">На этой неделе пар нет${n ? `<br><button class="btn" data-jump="${n.date}">Ближайшая: ${parse(n.date).getDate()} ${MN[parse(n.date).getMonth()]}, ${esc(n.start)}</button>` : ""}</div>`; }
  return html + "</div>";
}
function renderMonth(){
  const first = new Date(cur.getFullYear(), cur.getMonth(), 1), start = mondayOf(first);
  const dim = new Date(cur.getFullYear(), cur.getMonth() + 1, 0).getDate(), rows = Math.ceil((((first.getDay() + 6) % 7) + dim) / 7), seen = new Set();
  let html = '<div class="month">' + WDS.map(w => `<div class="wd">${w}</div>`).join("");
  for (let i = 0; i < rows * 7; i++) {
    const d = add(start, i), id = iso(d), ls = on(id), ks = [...new Set(ls.map(l => l.kind || "other"))]; ks.forEach(k => seen.add(k));
    html += `<div class="cell${d.getMonth() !== first.getMonth() ? " other" : ""}${id === iso(today) ? " today" : ""}${id === iso(cur) ? " sel" : ""}" data-d="${id}"><span class="num">${d.getDate()}</span>` +
      `<span class="dots">${ks.slice(0, 4).map(k => `<i style="background:var(--${k})"></i>`).join("")}</span>${ls.length ? `<span class="cnt">${ls.length}</span>` : ""}` +
      `<div class="its">${ls.slice(0, 3).map(l => `<div class="it" title="${esc(l.start + " " + l.subject + (l.room ? ", " + l.room : ""))}" style="border-color:var(--${l.kind || "other"})">${esc(l.start)} ${esc(l.subject)}</div>`).join("")}${ls.length > 3 ? `<div class="muted">+${ls.length - 3}</div>` : ""}</div></div>`;
  }
  html += "</div>" + (seen.size ? `<div class="legend">${Object.keys(KIND).filter(k => seen.has(k)).map(k => `<span><i style="background:var(--${k})"></i>${KIND[k]}</span>`).join("")}</div>` : "");
  const id = iso(cur), ls = on(id);
  return html + `<div class="dayh"><b>${WD[(cur.getDay() + 6) % 7]}, ${cur.getDate()} ${MN[cur.getMonth()]}</b><span class="muted">${ls.length ? ls.length + " " + plural(ls.length) : ""}</span></div>` + dayCard(cur, {head: false, one: true, none: noneBlock(id)});
}
function renderList(){
  const all = visibleLessons(L); if (!all.length) return `<div class="empty-all">Ничего не найдено.</div>`;
  const td = iso(today), past = all.filter(l => l.date < td), shown = (q || showPast) ? all : all.filter(l => l.date >= td);
  const pastDays = new Set(past.map(l => l.date)).size;
  let html = "";
  if (!q && pastDays) html += `<button class="btn sm wide-btn" data-act="past">${showPast ? "Скрыть прошедшие дни" : `Показать прошедшие дни (${pastDays})`}</button>`;
  if (!shown.length) return html + `<div class="empty-all">Предстоящих пар нет.</div>`;
  html += '<div class="days">'; let lastD = "", buf = "";
  const flush = () => { if (lastD) html += `<div class="day${lastD === td ? " today" : ""}"><h3 data-open="${lastD}"><span><span class="wl">${WD[(parse(lastD).getDay() + 6) % 7]}, ${parse(lastD).getDate()} ${MN[parse(lastD).getMonth()]} ${parse(lastD).getFullYear()}</span><span class="ws">${WDS[(parse(lastD).getDay() + 6) % 7]}, ${parse(lastD).getDate()} ${MNS[parse(lastD).getMonth()]} ${parse(lastD).getFullYear() % 100}</span></span></h3>${buf}</div>`; buf = ""; };
  for (const l of shown) { if (l.date !== lastD) { flush(); lastD = l.date; } buf += lessonHTML(l); }
  flush();
  return html + "</div>";
}

/* ---- верхняя панель ---- */
function titleOf(){
  const v = eff(), tiny = !WIDE.matches && innerWidth < 345;     // на самом узком экране (320 px) названия короче, чтобы дата помещалась целиком
  if (v === "day") return [`${cur.getDate()} ${MN[cur.getMonth()]}`, (tiny ? WDS[(cur.getDay() + 6) % 7] : WD[(cur.getDay() + 6) % 7]).toLowerCase() + (iso(cur) === iso(today) ? " · сегодня" : "")];
  if (v === "week") { const a = mondayOf(cur), b = add(a, 6);
    return [a.getMonth() === b.getMonth() ? `${a.getDate()} — ${b.getDate()} ${(tiny ? MNS : MN)[b.getMonth()]}` : `${a.getDate()} ${MNS[a.getMonth()]} — ${b.getDate()} ${MNS[b.getMonth()]}`, `неделя · ${b.getFullYear()}`]; }
  if (v === "month") return [MN1[cur.getMonth()], String(cur.getFullYear())];
  const n = visibleLessons(L).length; return ["Все пары", `${n} ${plural(n)}`];
}
function stripHTML(){
  const m = mondayOf(cur); let s = "";
  for (let i = 0; i < 7; i++) {
    const d = add(m, i), id = iso(d), ls = on(id), ks = [...new Set(ls.map(l => l.kind || "other"))].slice(0, 4);
    s += `<button class="sd${id === iso(cur) ? " sel" : ""}${id === iso(today) ? " today" : ""}${ls.length ? "" : " free"}" data-d="${id}" aria-label="${WD[i]}, ${d.getDate()} ${MN[d.getMonth()]}: ${ls.length} ${plural(ls.length)}">` +
         `<span class="w">${WDS[i]}</span><span class="n">${d.getDate()}</span><span class="dt">${ks.map(k => `<i style="background:var(--${k})"></i>`).join("")}</span></button>`;
  }
  return s;
}
function renderBar(){
  const v = eff(), [a, b] = titleOf();
  $("ttl").innerHTML = `<b><span>${esc(a)}</span></b><small>${esc(b)}</small>`;
  document.querySelectorAll("#view button,#vmenu button").forEach(x => x.classList.toggle("on", x.dataset.v === (weekOverview() ? "overview" : v)));
  $("twn").textContent = today.getDate();
  const t0 = iso(today); $("tw").classList.toggle("at", v === "day" ? iso(cur) === t0 : v === "week" ? iso(mondayOf(cur)) === iso(mondayOf(today)) : v === "month" ? (cur.getFullYear() === today.getFullYear() && cur.getMonth() === today.getMonth()) : false);
  $("prev").hidden = $("next").hidden = v === "list";
  const st = $("strip"); st.hidden = v !== "day"; if (v === "day") st.innerHTML = stripHTML();
  $("fdot").hidden = !filtersActive();
}
function fitWeek(){
  const overview = weekOverview();
  root.toggleAttribute("data-week-overview", overview);
  if (!overview) return;
  const main = $("main");
  const width = root.clientWidth;
  const availableHeight = innerHeight - document.querySelector(".bar").offsetHeight - 4;
  if (!width || availableHeight <= 0) return;
  root.style.setProperty("--week-width", Math.max(width, 24 + 180 * Number(root.dataset.cols)) + "px");
  // Считаем базу при масштабе 1. После уменьшения переносы строк могут изменить высоту.
  root.style.setProperty("--week-fit", 1);
  let factor = Math.min(1, width / main.offsetWidth, availableHeight / main.offsetHeight);
  for (let pass = 0; pass < 8; pass++) {
    root.style.setProperty("--week-fit", factor);
    const height = main.getBoundingClientRect().height;
    if (height <= availableHeight) break;
    factor *= (availableHeight - 8) / height;
  }
  weekFit = factor;
  root.style.setProperty("--week-fit", weekFit * overviewZoom);
}
function render(dir = 0){
  nowT = new Date().toTimeString().slice(0, 5);
  const m = $("main");
  if (!L.length) { m.innerHTML = `<div class="empty-all">Расписание пока не сохранено.</div>`; renderBar(); colsUi(); return; }
  const v = eff();
  m.innerHTML = v === "month" ? renderMonth() : v === "list" ? renderList() : v === "day" ? renderDay() : renderWeek();
  renderBar();
  colsUi();
  if (weekOverview()) m.className = "";
  else if (dir) { m.className = ""; void m.offsetWidth; m.className = "go-" + dir; }
}
function step(dir){
  const v = eff(); if (v === "list") return;
  if (v === "day") cur = add(cur, dir);
  else if (v === "week") cur = add(cur, 7 * dir);
  else { const d = new Date(cur.getFullYear(), cur.getMonth() + dir, 1), n = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate(); d.setDate(Math.min(cur.getDate(), n)); cur = d; }
  scrollTo(0, 0); render(dir);
}
function goDay(id, v){ cur = parse(id); if (v) view = v; q = ""; $("q").value = ""; scrollTo(0, 0); render(); }

/* ---- события ---- */
$("main").onclick = e => {
  const c = e.target.closest("[data-d],[data-open],[data-jump],[data-act]")
    || (weekOverview() && e.target.closest(".les")?.closest(".day")?.querySelector("[data-open]"));
  if (!c) return;
  if (c.dataset.act === "past") { showPast = !showPast; render(); return; }
  if (c.dataset.jump) { goDay(c.dataset.jump); return; }
  if (c.dataset.open) { goDay(c.dataset.open, "day"); return; }
  if (c.dataset.d) { cur = parse(c.dataset.d); render(); }
};
$("strip").onclick = e => { const c = e.target.closest("[data-d]"); if (c) { cur = parse(c.dataset.d); render(); } };
$("prev").onclick = () => step(-1); $("next").onclick = () => step(1);
$("tw").onclick = () => { cur = new Date(today); if (L.length) { const f = parse(L[0].date), la = parse(L[L.length - 1].date); if (cur < f) cur = f; else if (cur > la) cur = la; }
  scrollTo(0, 0); render(); };
const fToggle = on => { const o = on === undefined ? !$("fpanel").classList.contains("open") : on; $("fpanel").classList.toggle("open", o); $("fscrim").classList.toggle("open", o); $("fbtn").setAttribute("aria-expanded", o); };
$("fbtn").onclick = () => { popClose(); fToggle(); }; $("fscrim").onclick = $("fclose").onclick = () => fToggle(false);
document.addEventListener("keydown", e => { if (e.key === "Escape" && $("fpanel").classList.contains("open")) fToggle(false); });
const segs = (id, attr, val, cb) => { const el = $(id); el.querySelectorAll("button").forEach(b => b.classList.toggle("on", b.dataset[attr] === val));
  el.onclick = e => { const b = e.target.closest("button"); if (!b) return; el.querySelectorAll("button").forEach(x => x.classList.toggle("on", x === b)); cb(b.dataset[attr]); }; };
const setView = v => { if (v !== view) { overviewZoom = 1; $("mainScroll").scrollLeft = 0; } view = v; LS.set("rs_view", view); q = ""; $("q").value = ""; scrollTo(0, 0); render(); };
$("view").onclick = e => { const b = e.target.closest("button"); if (b) setView(b.dataset.v); };
/* всплывающие окошки: вид (нажатие на дату) и размер текста; закрываются нажатием мимо, Esc и открытием листа настроек */
const popClose = () => { ["vmenu", "zpop"].forEach(id => $(id).hidden = true); $("ttl").setAttribute("aria-expanded", "false"); $("zbtn").setAttribute("aria-expanded", "false"); };
const popOpen = (id, btn) => { const was = !$(id).hidden; popClose(); fToggle(false); if (was) return; $(id).hidden = false; $(btn).setAttribute("aria-expanded", "true"); };
$("ttl").onclick = () => { if (!WIDE.matches) popOpen("vmenu", "ttl"); };
$("zbtn").onclick = () => popOpen("zpop", "zbtn");
$("vmenu").onclick = e => { const b = e.target.closest("button"); if (!b) return; popClose(); setView(b.dataset.v); };
document.addEventListener("pointerdown", e => { if (!e.target.closest(".pop,#ttl,#zbtn")) popClose(); }, true);
document.addEventListener("keydown", e => { if (e.key === "Escape") popClose(); });
segs("sub", "s", sub, s => { sub = s; LS.set("rs_sub", s); render(); });
segs("who", "w", who, w => { who = w; LS.set("rs_who", w); render(); });
segs("smode", "m", smode, m => { smode = m; LS.set("rs_smode", m); render(); });
/* ---- размер текста: ползунок, «А−/А+» и щипок двумя пальцами; меняется только CSS-переменная, список не перестраивается ---- */
const ZOOM_HTML = `<div class="zc"><button class="ib" data-zs="-1" aria-label="Мельче"><span class="aa">A</span></button><input type="range" class="zr" min="${SC_MIN * 100}" max="${SC_MAX * 100}" step="1" aria-label="Размер текста"><button class="ib" data-zs="1" aria-label="Крупнее"><span class="aa">A</span></button></div>` +
  `<div class="zl"><span class="zv"></span><button class="btn sm" data-zs="0">Сбросить</button></div><p class="zoom-hint muted" hidden>Увеличьте щипком или ползунком. Нажмите на день или пару, чтобы открыть день.</p>`;
const COLS_BTNS = COLS.map(c => `<button data-c="${c}">${c === "auto" ? "Авто" : c}</button>`).join("");
$("zpop").innerHTML = ZOOM_HTML + `<div class="cl"><span>Колонки · неделя и список</span><div class="seg colseg">${COLS_BTNS}</div></div>`;
$("zsheet").innerHTML = ZOOM_HTML; $("csheet").innerHTML = COLS_BTNS;
function colsUi(){
  const overview = weekOverview();
  const fit = FIT_COLUMNS.matches && !printing && !overview;
  const width = root.clientWidth;
  const actual = overview && preferredCols === "auto" ? "4" : fittedCols(preferredCols, width, scale, fit);
  const grid = eff() === "week" || eff() === "list";
  const wideGrid = fit && grid && Number(preferredCols) > 1 && scale > 1;
  root.toggleAttribute("data-wide-grid", wideGrid);
  if (wideGrid) root.style.setProperty("--grid-width", Math.min(24 + 125 * Number(actual), width / SC_MIN) + "px");
  root.toggleAttribute("data-stack-time", fit && !wideGrid && width / scale < 255);
  if (root.dataset.cols !== actual) root.dataset.cols = actual;
  document.querySelectorAll(".colseg button").forEach(b => {
    const selected = b.dataset.c === preferredCols;
    b.classList.toggle("on", selected);
    b.setAttribute("aria-pressed", String(selected));
  });
  fitWeek();
  zoomControls();
}
function zoomControls(){
  const overview = weekOverview();
  const max = overview ? OVERVIEW_MAX : SC_MAX;
  const min = overview ? 1 : SC_MIN;
  const zoom = overview ? overviewZoom : scale;
  document.querySelectorAll(".zr").forEach(r => {
    r.min = min * 100;
    r.max = max * 100;
    r.value = Math.round(zoom * 100);
  });
  document.querySelectorAll(".zv").forEach(v => v.textContent = Math.round(zoom * 100) + " %");
  document.querySelectorAll("[data-zs='0']").forEach(b => b.textContent = overview ? "Вписать" : "Сбросить");
  document.querySelectorAll(".zoom-hint").forEach(h => { h.hidden = !overview; });
  $("zbtn").classList.toggle("on", zoom !== 1);
}
document.addEventListener("click", e => { const b = e.target.closest(".colseg button"); if (!b) return; preferredCols = goodCols(b.dataset.c); LS.set("rs_cols", preferredCols); colsUi(); });
const zoomUi = () => {
  colsUi();
};
const currentZoom = () => weekOverview() ? overviewZoom : scale;
const setScale = (z, save) => {
  if (weekOverview()) {
    overviewZoom = Math.min(OVERVIEW_MAX, Math.max(1, z));
    root.style.setProperty("--week-fit", weekFit * overviewZoom);
    if (overviewZoom === 1) $("mainScroll").scrollLeft = 0;
    zoomControls();
  } else {
    scale = goodScale(z);
    root.style.setProperty("--sc", scale);
    if (save) LS.set("rs_scale", String(scale));
    zoomUi();
  }
};
document.addEventListener("input", e => { if (e.target.classList && e.target.classList.contains("zr")) setScale(e.target.value / 100, false); });
document.addEventListener("change", e => { if (!weekOverview() && e.target.classList && e.target.classList.contains("zr")) LS.set("rs_scale", String(scale)); });
document.addEventListener("click", e => { const b = e.target.closest("[data-zs]"); if (!b) return; const d = +b.dataset.zs;
  setScale(d === 0 ? 1 : Math.round((currentZoom() + d * (weekOverview() ? .25 : .1)) * 20) / 20, true); });
let pz = null;      // щипок: пока два пальца на экране
const tdist = t => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);
document.addEventListener("touchstart", e => {
  if (e.touches.length !== 2 || e.target.closest(".pop,.fpanel")) { if (e.touches.length > 2) pz = null; return; }
  const t = e.touches, my = (t[0].clientY + t[1].clientY) / 2, el = document.elementFromPoint((t[0].clientX + t[1].clientX) / 2, my);
  const a = el && el.closest("main") ? (el.closest(".les,.cell,.day,.dayh,.now,.none,.legend") || el.closest("main > *")) : null;   // за что «держимся», чтобы то, что под пальцами, осталось на месте
  const mx = (t[0].clientX + t[1].clientX) / 2, box = a?.getBoundingClientRect();
  const s0 = currentZoom();
  pz = {d0: Math.max(1, tdist(t)), s0, mx, my, a, off: box ? my - box.top : 0,
        left: box ? mx - box.left : 0, raf: 0, z: s0};
}, {passive: true});
/* обработчики пассивные: страница листается без задержки (отменять жест не нужно — браузерный масштаб выключен через touch-action). Если двумя пальцами ещё и сдвинули —
   якорь ставится под текущую середину между пальцами, поэтому прокрутка и масштаб складываются, а не борются */
document.addEventListener("touchmove", e => {
  if (!pz || e.touches.length !== 2) return;
  pz.z = pz.s0 * tdist(e.touches) / pz.d0;
  pz.cx = (e.touches[0].clientX + e.touches[1].clientX) / 2;
  pz.cy = (e.touches[0].clientY + e.touches[1].clientY) / 2;
  if (pz.raf) return;
  pz.raf = requestAnimationFrame(() => { const p = pz; if (!p) return; p.raf = 0; setScale(p.z, false);
    if (p.a && p.a.isConnected) {
      const ratio = currentZoom() / p.s0, box = p.a.getBoundingClientRect();
      const dx = box.left + p.left * ratio - p.cx, dy = box.top + p.off * ratio - p.cy;
      if (Math.abs(dx) >= 1) $("mainScroll").scrollLeft += dx;
      if (Math.abs(dy) >= 1) scrollBy(0, dy);
    } });
}, {passive: true});
const pzEnd = e => {
  if (!pz || e.touches.length >= 2) return;
  if (pz.raf) cancelAnimationFrame(pz.raf);
  setScale(pz.z, true);
  pz = null;
};
document.addEventListener("touchend", pzEnd, {passive: true}); document.addEventListener("touchcancel", pzEnd, {passive: true});
$("appset").onclick = () => { try { parent.postMessage({moSched: "settings"}, location.origin); } catch (e) {} };
if (parent !== window) $("appset").hidden = false;
const lookUi = () => {
  segs("dens", "d", root.dataset.dens, d => { LS.set("rs_dens", d); applyLook(); render(); });
  zoomUi();
  $("lfields").innerHTML = LF.map(([f, t]) => `<span class="chip ${LS.get(lfKey(f), "1") === "0" ? "off" : ""}" data-f="${f}">${t}</span>`).join("");
};
$("lfields").onclick = e => { const c = e.target.closest(".chip"); if (!c) return; const k = lfKey(c.dataset.f), off = LS.get(k, "1") === "0";
  LS.set(k, off ? "1" : "0"); c.classList.toggle("off", !off); applyLook(); render(); };
lookUi();
/* приложение (окно «Вид») поменяло общие настройки — перечитываем: сообщением из окна-родителя и по событию storage */
const rereadLook = () => { scale = goodScale(LS.get("rs_scale", "1")); root.style.setProperty("--sc", scale); applyLook(); lookUi(); render(); };
addEventListener("storage", e => { if (e.key && e.key.startsWith("rs_")) rereadLook(); });
addEventListener("message", e => { if (e.origin === location.origin && e.data && e.data.moView) rereadLook(); });
$("q").oninput = e => { q = e.target.value.trim().toLowerCase(); render(); };
if (!(hasMe && hasGroup)) $("whoBox").hidden = true;
if (!streamList.length) $("streams").hidden = true;
$("slist").innerHTML = streamList.map(([c, t]) => `<label><input type="checkbox" data-c="${esc(c)}" ${mine.has(c) ? "checked" : ""}><span><b>${esc(c)}</b> <small>${esc(t)}</small></span></label>`).join("");
$("slist").onchange = e => { const c = e.target.dataset.c; if (!c) return; e.target.checked ? mine.add(c) : mine.delete(c); LS.set("rs_streams", JSON.stringify([...mine])); render(); };
const kc = $("kinds");
kc.innerHTML = Object.entries(KIND).map(([k, t]) => `<span class="chip ${kinds.has(k) ? "off" : ""}" data-k="${k}"><i style="background:var(--${k})"></i>${t}</span>`).join("");
kc.onclick = e => { const c = e.target.closest(".chip"); if (!c) return; const k = c.dataset.k; kinds.has(k) ? kinds.delete(k) : kinds.add(k);
  c.classList.toggle("off"); LS.set("rs_kinds", JSON.stringify([...kinds])); render(); };
if (!OWN) $("other").hidden = false;
$("foot").innerHTML = `Расписание ${esc(M.group || "")} · сохранено ${esc(M.generated || "")}${M.changed ? " · на сайте изменено " + esc(M.changed) : ""} · пар: ${new Set(L.map(l => l.occurrence)).size}${L.length ? " · " + ru(L[0].date) + " — " + ru(L[L.length - 1].date) : ""}<br>` +
  "Сохранено для офлайна — открывается и без интернета. Источники: " + Object.entries(M.sites || {}).filter(([k, u]) => u).map(([k, u]) => `<a href="${esc(u)}">${esc((M.sources || {})[k] || k)}</a>`).join(" · ");
$("foot").onclick = e => {
  const link = e.target.closest("a[href]");
  if (!link || parent === window || !/^https?:$/.test(link.protocol)) return;
  e.preventDefault();
  parent.postMessage({moSched: "source", url: link.href}, location.origin);
};

/* свайп влево/вправо — следующий/прошлый день, неделя, месяц; стрелки на клавиатуре — то же самое */
let tx = 0, ty = 0, tt = 0, tOk = false;
document.addEventListener("touchstart", e => {
  const scroller = e.target.closest("#mainScroll");
  const panning = scroller && scroller.scrollWidth > scroller.clientWidth + 1;
  tOk = e.touches.length === 1 && !panning && !e.target.closest(".fpanel,input,select,details"); if (tOk) { tx = e.touches[0].clientX; ty = e.touches[0].clientY; tt = Date.now(); } }, {passive: true});
document.addEventListener("touchend", e => { if (!tOk) return; tOk = false; const t = e.changedTouches[0], dx = t.clientX - tx, dy = t.clientY - ty;
  if (Date.now() - tt < 800 && Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.7) step(dx < 0 ? 1 : -1); }, {passive: true});
document.addEventListener("keydown", e => { if (e.target.closest("input,select,textarea") || e.altKey || e.ctrlKey || e.metaKey) return;
  if (e.key === "ArrowLeft") step(-1); else if (e.key === "ArrowRight") step(1); });
/* экран повернули / окно изменили — перестраиваем; приложение вернулось на экран или прошла минута — обновляем «сейчас» */
const sync = () => { root.classList.toggle("wide", WIDE.matches); $("ttl").disabled = WIDE.matches; popClose(); };
addEventListener("resize", () => { if (L.length) renderBar(); colsUi(); });
if (window.ResizeObserver) new ResizeObserver(fitWeek).observe(document.querySelector(".bar"));
sync(); (WIDE.addEventListener ? WIDE.addEventListener("change", () => { sync(); render(); }) : WIDE.addListener(() => { sync(); render(); }));
document.addEventListener("visibilitychange", () => { if (!document.hidden) render(); });
setInterval(() => { if (!document.hidden && new Date().toTimeString().slice(0, 5) !== nowT) render(); }, 30000);
addEventListener("beforeprint", () => { printing = true; colsUi(); render(); }); addEventListener("afterprint", () => { printing = false; colsUi(); render(); });
/* в первый раз: если на выбранной неделе пар нет, а дальше они есть — показываем ближайшую неделю */
if (eff() === "week") { const m = mondayOf(cur); if (!Array.from({length: 7}, (_, i) => iso(add(m, i))).some(d => on(d).length)) { const f = L.find(l => parse(l.date) > cur); if (f) cur = parse(f.date); } }
render();
</script></body></html>"""


def run_cli(out_dir, group, sources, kind, start=None, end=None, pdf=True, rep=None, control=None, use_proxy=False,
            urls=None, page_delay=mo.PAGE_DELAY, creds=None, cookies=None, excel=None, source_settings=None):
    rep = rep or mo.ConsoleReporter()
    control = control or mo.Control()
    job = ScheduleJob(out_dir, group, sources, rep, control, urls=urls, pdf=pdf, use_system_proxy=use_proxy,
                      page_delay=page_delay, creds=creds, cookies=cookies, excel=excel, source_settings=source_settings)
    res = job.run(kind, start, end)
    if job.excel_out:
        try:
            v = mo.Vault()
            v.save_settings({**v.load_settings(), "schedule_excel": job.excel_out})
        except Exception:
            pass
    rep.log(f"Расписание сохранено: {res['total']} пар → {Path(out_dir) / SCHEDULE_DIR / 'index.html'}")
    return res
