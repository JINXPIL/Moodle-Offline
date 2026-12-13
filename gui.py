#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Moodle Offline — графический интерфейс.

Локальный веб-интерфейс (только 127.0.0.1) в отдельном окне Microsoft Edge/Chrome в режиме приложения:
без адресной строки, светлая/тёмная тема по системе, карточки курсов, менеджер загрузок, светофор сервера.

    python gui.py              — открыть интерфейс
    python gui.py --sync       — быстрая синхронизация без окна (для планировщика), см. moodle_offline.py --help
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import mimetypes
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from collections import deque
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler
from httpbind import QuickHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import ai
import android
import desktop
import dl_rules
import moodle_offline as mo
import datadir
import deadlines
from accounts import Accounts
import news
import notes
import search
import uistate
import watch
import electives as el
import folders
import iotapi
import ispring
import lk
import oldver
import office_preview
import powerpoint_preview
import mcp_server
import qr
import reader
import reserve
import schedule as sched
import sch_book as book
import xlsx_schedule as xs
import transfer
import updater

UI_DIR = Path(os.environ.get("MOODLE_OFFLINE_UI") or (Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "ui"))
TASK_NAME = "MoodleOffline - ночная синхронизация"
SSO_DOMAIN = "sevsu.ru"      # единый вход вуза: auth.sevsu.ru, iot.sevsu.ru, timetable.sevsu.ru
HEARTBEAT_IDLE = 30
CLOSE_GRACE = 3.0           # сколько сервер ещё живёт после просьбы новой версии закрыться: окну нужно успеть закрыть себя
HEARTBEAT_BUSY = 60
# Когда считать, что окна больше нет. Раньше хватало 25 секунд без запроса состояния, но свёрнутое или «уснувшее» окно браузера
# запросы почти не шлёт (таймеры в нём замедляют до раза в минуту или замораживают совсем), и программа закрывалась у живого окна.
WINDOW_FIRST_WAIT = 60.0            # окно ещё ни разу не отозвалось (запуск без окна, браузер не открылся)
WINDOW_BYE_GRACE = 15.0             # окно сообщило «закрываюсь» (/api/bye) и не вернулось: F5 и перезагрузка страницы успевают вернуться
IOT_CONNECT_TIMEOUT = 8.0           # действие с iot.sevsu.ru из окна: сколько ждать соединения, секунд
IOT_READ_TIMEOUT = 30.0              # …и ответа (сохранение выбора в час пик бывает медленным)
WINDOW_SILENCE_LIMIT = 12 * 3600.0  # окно давно молчит и не прощалось (браузер убили, ПК завис): страховка, не обычный путь
SLEEP_GAP = 45.0                    # между двумя проходами сторожа прошло больше — компьютер спал: окну нужно время очнуться
ERROR_LOG = "errors.log"            # сбои внутри программы (без паролей и ключей): для разбора, когда «что-то перестало отвечать»
ERROR_LOG_MAX = 200_000
_ERR_SEEN: dict = {}                # (где, что) → когда писали в последний раз: одинаковый сбой каждые 5 секунд журнал не засоряет
DIAGNOSTIC_LOG = "diagnostics.log"
DIAGNOSTIC_LOG_MAX = 256 * 1024


def scrub(text, limit: int = 400) -> str:
    return mo.scrub_log(text)[:limit]


def log_error(where: str, exc: BaseException, rep=None) -> str:
    """Записать сбой внутри программы: errors.log в папке данных и «Журнал» окна. Только тип, сжатое сообщение и имена
    строк кода — без паролей, ключей и cookies. → короткое описание («TypeError: …»)."""
    import traceback
    short = f"{type(exc).__name__}: {scrub(exc)}"
    now = time.monotonic()
    key = (where, short)
    if now - _ERR_SEEN.get(key, -1e9) < 600:
        return short
    _ERR_SEEN[key] = now
    try:
        frames = [f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in traceback.extract_tb(exc.__traceback__)[-6:]]
    except Exception:           # noqa: BLE001
        frames = []
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} [{where}] {short}" + (f"  ← {' > '.join(frames)}" if frames else "")
    try:
        path = mo.DATA_DIR / ERROR_LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > ERROR_LOG_MAX:      # файл не растёт бесконечно: оставляем вторую половину
            tail = path.read_text(encoding="utf-8", errors="replace")[-ERROR_LOG_MAX // 2:]
            path.write_text(tail[tail.find("\n") + 1:], encoding="utf-8")
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    if rep is not None:
        try:
            rep.log(f"Сбой внутри программы ({where}): {short}", "warn")
        except Exception:       # noqa: BLE001
            pass
    return short
ANDROID = android.is_android()      # на телефоне окно — это браузер, а программа живёт в Termux
CAL_WATCH_EVERY = 300         # как часто (сек) проверять «горящие» сроки, пока открыто окно


# ════════════════════════════════════════════════════════════════════════════
#  ОТЧЁТЧИК ДЛЯ GUI: журнал, текущий файл, список загрузок
# ════════════════════════════════════════════════════════════════════════════
class IotReporter:
    """Отчётчик для iot.sevsu.ru: журнал общий, а состояние связи не трогаем. Иначе сбой сайта элективов
    переключал бы индикатор «Moodle недоступен» в шапке, хотя Moodle тут ни при чём — это другой сайт."""

    def __init__(self, rep):
        self._rep = rep

    def __getattr__(self, name):
        return getattr(self._rep, name)

    def net_status(self, status, detail=""):
        pass

    def state_hint(self, state):
        pass

    def recovered(self, waited_seconds):
        pass


class GuiReporter(mo.Reporter):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.glock = threading.Lock()
        self.lines = deque(maxlen=1500)
        self.seq = 0
        self.diagnostic_log = Path(app.data_dir) / DIAGNOSTIC_LOG if getattr(app, "data_dir", None) else None
        self.downloads = deque(maxlen=400)
        self.dseq = 0
        self.reset()

    def reset(self):
        self.file = None
        self.schedule_step = None
        self.course_info = None
        self.item_info = None
        self.run_dseq = self.dseq
        self.counts = {"new": 0, "skipped": 0, "failed": 0, "bytes": 0}
        self.tot_bytes = 0                       # сколько байт скачано в этом запуске (для общей скорости)
        self.samples = deque(maxlen=200)         # (время, tot_bytes) — раз в полсекунды
        self._smp_t = 0.0
        self.plan_courses = []                   # очередь курсов запуска: [{"id", "name", "state"}]
        self._plan_ix = {}

    def schedule_progress(self, step, detail, saved=False):
        revision = (self.schedule_step or {}).get("revision", 0)
        self.schedule_step = {"step": step, "detail": detail, "revision": revision + int(saved)}

    def emit(self, msg, level):
        now = datetime.now().astimezone()
        msg = mo.scrub_log(msg).strip("\n")
        with self.glock:
            self.seq += 1
            self.lines.append({"seq": self.seq, "t": now.strftime("%H:%M:%S"), "level": level, "msg": msg})
            if self.diagnostic_log is not None:
                entry = f"{now.isoformat(timespec='seconds')} [{level}] {msg[:8000]}\n".encode("utf-8")
                with contextlib.suppress(OSError):
                    self.diagnostic_log.parent.mkdir(parents=True, exist_ok=True)
                    if (self.diagnostic_log.exists()
                            and self.diagnostic_log.stat().st_size + len(entry) > DIAGNOSTIC_LOG_MAX):
                        self.diagnostic_log.replace(self.diagnostic_log.with_suffix(".log.1"))
                    with self.diagnostic_log.open("ab") as log:
                        log.write(entry)

    def diagnostic_text(self):
        older = self.diagnostic_log.with_suffix(".log.1")
        with self.glock:
            return mo.scrub_log("".join(path.read_text(encoding="utf-8", errors="replace")
                                        for path in (older, self.diagnostic_log) if path.is_file()))

    def plan(self, courses):
        self.plan_courses = [{"id": c.id, "name": c.fullname or str(c.id), "state": "wait", "new": 0, "skip": 0, "fail": 0, "bytes": 0}
                             for c in courses]
        self._plan_ix = {p["id"]: p for p in self.plan_courses}

    def course(self, i, n, course):
        super().course(i, n, course)
        for p in self.plan_courses:              # прежний курс закончен, этот — «сейчас»
            if p["state"] == "now":
                p["state"] = "done"
        p = self._plan_ix.get(course.id)
        if p:
            p["state"] = "now"
            if course.fullname:
                p["name"] = course.fullname
        self.course_info = {"i": i, "n": n, "name": course.fullname, "id": course.id}
        self.item_info = None

    def item(self, i, n, sec, it):
        super().item(i, n, sec, it)
        self.item_info = {"i": i, "n": n, "name": it.name, "kind": it.kind, "section": sec.name}

    def file_start(self, title, total, initial=0, quiet=False):
        now = time.monotonic()
        self.file = {"title": title, "total": total, "done": initial, "speed": 0.0, "_t": now, "_d": initial,
                     "_last": initial, "_last_rx": now, "quiet": quiet}

    def file_progress(self, done):
        f = self.file
        if not f:
            return
        now = time.monotonic()
        if done > f["_last"]:
            self.tot_bytes += done - f["_last"]
            f["_last_rx"] = now
        f["_last"] = f["done"] = done
        if now - self._smp_t >= 0.5:
            self.samples.append((now, self.tot_bytes))
            self._smp_t = now
        dt = now - f["_t"]
        if dt >= 0.4:
            inst = (done - f["_d"]) / dt
            f["speed"] = inst if f["speed"] == 0 else 0.6 * f["speed"] + 0.4 * inst
            f["_t"], f["_d"] = now, done

    def file_end(self, status):
        self.file = None

    def net_status(self, status, detail=""):
        self.app.set_net(status, detail)

    def state_hint(self, state):
        self.app.job_hint = state

    def recovered(self, waited_seconds):
        if waited_seconds > 60:
            mo.notify(mo.APP_NAME, "Moodle снова доступен! Продолжаю загрузку.")

    def finish_courses(self, aborted):
        for p in self.plan_courses:
            if p["state"] == "now":
                p["state"] = "stopped" if aborted == "stopped" else "fail" if aborted else "done"
        self.course_info = self.item_info = self.file = None

    def _plan_now(self):
        return self._plan_ix.get((self.course_info or {}).get("id"))

    def saved(self, rel_out, title, size, status):
        p = self._plan_now()
        if status in ("new", "page"):
            self.counts["new"] += 1
            self.counts["bytes"] += size or 0
            if p:
                p["new"] += 1
                p["bytes"] += size or 0
        elif status in ("skipped", "copied"):
            self.counts["skipped"] += 1
            if p:
                p["skip"] += 1
        if status == "skipped":
            return
        with self.glock:
            self.dseq += 1
            self.downloads.appendleft({"id": self.dseq, "path": rel_out, "title": title, "size": size,
                                       "status": status, "t": datetime.now().strftime("%H:%M"),
                                       "course": (self.course_info or {}).get("name", ""),
                                       "cid": (self.course_info or {}).get("id")})

    def failed(self, entry):
        self.counts["failed"] += 1
        p = self._plan_now()
        if p:
            p["fail"] += 1
        with self.glock:
            self.dseq += 1
            self.downloads.appendleft({"id": self.dseq, "path": "", "title": entry.get("item", ""),
                                       "size": 0, "status": "fail", "error": entry.get("error", ""),
                                       "url": entry.get("url", ""), "t": datetime.now().strftime("%H:%M"),
                                       "course": entry.get("course", ""), "cid": (self.course_info or {}).get("id")})

    def overall(self):
        """Общий ход запуска: процент (по курсам и элементам), скорость за последние 10 с, скачано байт."""
        ci, ii, f = self.course_info, self.item_info, self.file
        if not ci:
            return None
        frac = 0.0
        if ii and ii.get("n"):
            part = (f["done"] / f["total"]) if f and f.get("total") else 0.0
            frac = min(1.0, (ii["i"] - 1 + min(1.0, part)) / ii["n"])
        pct = min(100.0, 100.0 * (ci["i"] - 1 + frac) / max(ci["n"], 1))
        now = time.monotonic()
        pts = [(t, b) for t, b in list(self.samples) if now - t <= 10.0]
        speed = (self.tot_bytes - pts[0][1]) / max(now - pts[0][0], 1.0) if pts else 0.0
        return {"pct": round(pct, 1), "ci": ci["i"], "cn": ci["n"], "bytes": self.tot_bytes, "speed": max(speed, 0.0)}

    def snapshot(self, since, dsince=None):
        with self.glock:
            lines = [ln for ln in self.lines if ln["seq"] > since]
            # окно запоминает уже полученное и просит только новое (dsince); без него — последние 150, как раньше
            downloads = list(self.downloads)[:150] if dsince is None else [d for d in self.downloads if d["id"] > dsince]
        f = self.file
        fs = None
        if f:
            eta = (f["total"] - f["done"]) / f["speed"] if f["total"] and f["speed"] > 1 else None
            fs = {"title": f["title"], "total": f["total"], "done": f["done"], "speed": f["speed"], "eta": eta,
                  "archive": f["title"] == mo.ARCHIVE_STEP}
        result = getattr(self.app, "last_result", None) or {}
        ended = ("stopped" if result.get("aborted") == "stopped" else "done" if result.get("ok", True) else "fail")
        return {"lines": lines, "seq": self.seq, "downloads": downloads, "file": fs,
                "course": self.course_info, "item": self.item_info, "schedule_step": self.schedule_step,
                "counts": dict(self.counts),
                "overall": self.overall(), "dseq": self.dseq, "run_dseq": self.run_dseq,
                "plan": [dict(p, state=ended if p["state"] == "now" and self.app.job_state == "idle" else p["state"])
                         for p in self.plan_courses]}


# ════════════════════════════════════════════════════════════════════════════
#  СОСТОЯНИЕ ПРИЛОЖЕНИЯ
# ════════════════════════════════════════════════════════════════════════════
class App:
    _data_dir = _default_out = None

    def __init__(self, data_dir=None, default_out=None, *, accounts=None, account_id="default"):
        self._data_dir, self._default_out = data_dir, default_out
        self.accounts, self.account_id = accounts, account_id
        self.auth_lock = threading.Lock()
        self.structure_lock = threading.Lock()
        self.structure_next = 0.0
        self.requests_in_flight = 0
        self.server_port = None
        self.lock = threading.RLock()
        self.vault = mo.Vault(data_dir)
        self.settings = self.vault.load_settings()
        self.settings.setdefault("base_url", mo.DEFAULT_URL)
        self.settings.setdefault("mode", 1)
        self.settings.setdefault("out_dir", str(self.default_out))
        self.ui = uistate.Store(self.data_dir)          # настройки окна (вид, тема…) — переживают перезапуск и обновление
        self.rep = GuiReporter(self)
        self.rep.log(f"{mo.APP_NAME} {mo.VERSION} · {('Android' if ANDROID else sys.platform)} · запуск профиля")
        if getattr(self.vault, "restored", ""):
            self.rep.log(self.vault.restored, "warn")
        self.idle_control = mo.Control()
        self.control = None
        self.client: mo.MoodleClient | None = None
        self.user_name = ""
        self.courses: list[mo.Course] = []
        self.login_state = "idle"     # idle | logging | ok | error
        self.login_error = ""
        self.job_thread = None
        self.job_state = "idle"       # idle | running | paused | stopping | waiting_server | waiting_window
        self.job_hint = "running"
        self.job_kind = ""
        self.job_started = None
        self.job_finished = None
        self.last_result = None
        self.armed = None             # параметры задания, которое стартует, когда сервер поднимется
        self.download_queue = deque()
        self.active_course_ids = ()
        self.completed_course_ids = set()
        self.net = {"status": "unknown", "detail": "", "latency": None, "checked": None}
        try:
            self.settings["indicator_url"] = mo.normalize_probe_url(self.settings.get("indicator_url", ""))
        except ValueError:
            self.settings["indicator_url"] = ""
        self.indicator_lock = threading.Lock()
        self.indicator = {}
        self.geo = {"ip": None, "cc": None, "checked": False, "warning": ""}
        self.started = time.monotonic()
        self.last_poll = self.started
        self.polled = False           # окно хотя бы раз спрашивало состояние
        self.bye_at = 0.0             # когда окно сказало «закрываюсь» (0 — не говорило или уже вернулось)
        self._tick_at = self.started  # прошлый проход сторожа: по разрыву видно, что компьютер спал
        self.token = secrets.token_urlsafe(18)
        self.mcp: mcp_server.McpServer | None = None      # доступ для внешних нейросетей (раздел 3ж README)
        self.mcp_error = ""
        self._mcp_busy = threading.Lock()                 # start/stop сервера — по одному (стартовый поток и окно)
        self.mcp_log = mcp_server.AccessLog()
        self.mcp_tools = mcp_server.Tools(lambda: Path(self.settings.get("out_dir") or self.default_out),
                                          lambda: {k: v for k, v in self.mcp_cfg().items() if k in ("materials", "notes")})
        self.shutdown = threading.Event()
        self.closing_why = ""         # зачем: "restart" (кнопка) / "update" (новая версия) — чтобы окно написало верно, даже если пропустило промежуточное состояние
        self.closing = ""             # почему эта копия закрывается: "update" (ставит новую версию) / "replaced" (новая просит место); окна по этому закрываются сами
        self.el_lock = threading.Lock()
        self.lk_lock = threading.Lock()       # «Успеваемость»: одно обновление за раз
        self.ov_lock = threading.Lock()       # «Старые версии программы»: поиск и удаление не мешают друг другу
        self.reader_lock = threading.Lock()     # читалка: по одному запросу к Moodle за раз
        self.electives_checked = 0.0
        self.el_ctl = None             # Control идущего действия с iot.sevsu.ru («Отмена» его останавливает)
        self.el_gen = 0                # растёт при каждой «Отмене»: действия, ждавшие очереди, не запускаются
        self.el_busy = False
        self.upd_lock = threading.Lock()      # одна проверка обновлений за раз
        self.upd_install = {"state": "idle", "done": 0, "total": 0, "error": "", "version": ""}   # состояние установки обновления
        self.offline = {"reason": "", "since": "", "cached": ""}   # офлайн-режим: работаем с сохранённым
        self.relogin_tried = 0.0
        self.tracker = watch.Tracker()          # упал / ожил: по ряду проверок
        self.wlock = watch.Lock(self.data_dir, "окно")    # кто ведёт автообновление: окно или консольное слежение
        self.wlock_at = -99.0
        self.auto_why = ""                      # почему автообновление пока не запущено (для подписи в окне)
        self.auto_section = ""
        self.auto_download_progress = (0, 0)
        self.android_download_done: threading.Event | None = None
        self.quiet_auto = False
        self.keep_running = ANDROID             # не выходить, когда страницу закрыли (на телефоне браузер часто в фоне)
        self.window_seen = False                # приложение .apk: окно уже запрашивало состояние (для проверки в эмуляторе)
        self.probe_kick = False                 # настройки таймера сменили — проверить сайт сразу, не ждать старого интервала
        self.probe_lock = threading.Lock()
        self._news = None             # (путь, NewsLog)
        self._cal = None              # (путь, deadlines.Store)
        self.cal_checked = 0.0        # когда в последний раз проверяли «горящие» сроки (monotonic)
        self._cal_badge, self._cal_badge_at = 0, -99.0     # значок на вкладке «Календарь» (кэш на 20 секунд)
        self._search = None           # (путь, search.Index)
        self.search_ev = threading.Event()      # остановка индексации
        self.search_thread = None
        self.search_prog = {"running": False, "phase": "", "done": 0, "total": 0, "current": ""}
        self.search_last = None       # итог последней индексации: {"ok", "text", ...}
        self.ai_jobs: dict = {}       # запросы к нейросети: номер → состояние (последние несколько)
        self.tr_sender = None         # раздача данных по Wi-Fi (transfer.Sender)
        self.tr_ip = None
        self.tr_last = None           # итог последнего переноса: {"ok", "kind", "text", ...}

    @property
    def data_dir(self):
        return self._data_dir or mo.DATA_DIR

    @property
    def default_out(self):
        return self._default_out or mo.DEFAULT_OUT

    def out_conflict(self, path):
        if self.accounts and self.accounts.overlaps(self.account_id, path or self.default_out):
            return "Эта папка используется другим аккаунтом. Выберите отдельную папку."
        return ""

    # ── где хранятся данные и перенос с прошлой версии ──
    def data_info(self) -> dict:
        mode = mo.PLAN.mode if self.data_dir == mo.PLAN.data_dir else "custom"
        return {"dir": str(self.data_dir), "mode": mode, "out": str(self.settings.get("out_dir") or self.default_out),
                "notice": datadir.pending_notice(self.data_dir)}

    def data_import(self, path: str) -> dict:
        """Копирует данные прошлой версии из указанной папки и сразу подхватывает их (вход, настройки, курсы)."""
        if self.accounts and (self.account_id != Accounts.LEGACY or len(self.accounts.data["ids"]) > 1):
            return {"ok": False, "error": "Для этого аккаунта воспользуйтесь разделом «Перенос данных»."}
        try:
            info = datadir.import_from(Path(path), datadir.Plan(mo.PLAN.mode, mo.APP_DIR, self.data_dir, self.default_out), overwrite=True)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        except OSError as e:
            return {"ok": False, "error": mo.describe_error(e)}
        with self.lock:
            self.settings = self.vault.load_settings()
        self.rep.log(f"Данные перенесены из {info['from']} (файлов: {info['files']}).")
        if self.login_state != "ok" and self.vault.load_secret():
            threading.Thread(target=self.try_saved_login, daemon=True).start()
        return {"ok": True, **info}

    def save_settings(self):
        with self.lock:
            self.vault.save_settings(self.settings)

    def new_client(self, base=None) -> mo.MoodleClient:
        st = self.settings
        return mo.MoodleClient(
            base or st.get("base_url") or mo.DEFAULT_URL,
            page_delay=mo.parse_delay(st.get("page_delay"), mo.COURSE_PAGE_DELAY),
            file_delay=mo.parse_delay(st.get("file_delay"), mo.FILE_DELAY),
            wait_minutes=int(st.get("wait_minutes", mo.WAIT_SERVER_MINUTES)),
            use_system_proxy=bool(st.get("use_system_proxy")),
            control=self.idle_control, reporter=self.rep, login_debug_dir=self.data_dir)

    # ── светофор ──
    def set_net(self, status, detail="", latency=None):
        with self.lock:
            prev = self.net["status"]
            self.net = {"status": status, "detail": detail, "latency": latency,
                        "checked": datetime.now().strftime("%H:%M:%S"), "paused": ""}
        if prev == "down" and status in ("ok", "slow"):
            self.on_server_up()

    def probe_moodle(self, manual=False):
        """Ручная проверка не зависит от таймера. Одновременные проверки используют один результат."""
        if not self.probe_lock.acquire(blocking=False):
            return {"ok": True, "checking": True}
        try:
            # У ручной проверки своя сессия: сессию загрузчика может использовать его поток ожидания.
            client = self.new_client() if manual else self.client or self.new_client()
            st, dt = client.probe()
            if self.shutdown.is_set():
                return {"ok": False}
            self.set_net(st, getattr(client, "probe_detail", "") or ("" if dt is None else f"{dt:.1f} с"), dt)
            if not manual:
                self.watch_feed(st)
            return {"ok": True, "net": self.net}
        finally:
            self.probe_lock.release()

    def indicator_state(self):
        with self.lock:
            url = self.settings.get("indicator_url")
            if not url:
                return {**self.net, "checking": self.probe_lock.locked()}
            current = self.indicator
            return {"status": "unknown", **current, "host": urlparse(url).netloc,
                    "checking": self.indicator_lock.locked()}

    def probe_indicator(self):
        with self.lock:
            url = self.settings.get("indicator_url")
            use_system_proxy = bool(self.settings.get("use_system_proxy"))
        if not url:
            return self.probe_moodle(manual=True)
        if not self.indicator_lock.acquire(blocking=False):
            return {"ok": True, "checking": True}
        try:
            status, detail, latency = mo.probe_http_endpoint(url, use_system_proxy=use_system_proxy)
            with self.lock:
                if url == self.settings.get("indicator_url"):
                    self.indicator = {"status": status, "detail": detail, "latency": latency,
                                      "checked": datetime.now().strftime("%H:%M:%S")}
        finally:
            self.indicator_lock.release()
        return {"ok": True, "net": self.indicator_state()}

    def note_poll(self):
        """Окно спросило состояние: оно живо и ничего не закрывало."""
        self.last_poll = time.monotonic()
        self.polled = True
        self.bye_at = 0.0

    def window_gone(self, now: float | None = None) -> bool:
        """Окна больше нет? Решает только «прощание» окна (/api/bye) — а не тишина: у свёрнутого окна тишина в порядке вещей."""
        now = time.monotonic() if now is None else now
        if self.bye_at:
            return now - self.bye_at > WINDOW_BYE_GRACE
        if not self.polled:
            return now - self.started > WINDOW_FIRST_WAIT
        return now - self.last_poll > WINDOW_SILENCE_LIMIT

    def heartbeat_loop(self):
        """Светофор: запрос к сайту по таймеру из настроек (по умолчанию раз в 15 минут).
        Заодно раз в 5 с проверяем, открыто ли окно (если закрыли и ничего не качается — выходим) и не пора ли автообновление."""
        next_probe = 0.0
        while not self.shutdown.is_set():
            try:
                now = time.monotonic()
                if now >= next_probe or self.probe_kick:
                    self.probe_kick = False
                    cfg = watch.normalize(self.settings.get("watch"))
                    chk = cfg["check"]
                    waiting = (bool(self.armed) or self.login_state == "offline"
                               or (self.net["status"] == "down" and cfg["auto"]["enabled"]))
                    active = chk["enabled"] and watch.in_window(chk["window"], datetime.now())
                    if active or waiting:
                        try:
                            self.probe_moodle()
                        except Exception as e:
                            log_error("проверка Moodle", e, self.rep)
                    else:
                        with self.lock:
                            if not self.probe_lock.locked():
                                self.net["paused"] = "проверка выключена" if not chk["enabled"] else "вне заданного времени"
                    if self.settings.get("indicator_url"):
                        if active:
                            try:
                                self.probe_indicator()
                            except Exception as e:
                                log_error("проверка адреса индикатора", e, self.rep)
                        else:
                            with self.lock:
                                if not self.indicator_lock.locked():
                                    self.indicator["paused"] = ("проверка выключена" if not chk["enabled"]
                                                                else "вне заданного времени")
                    interval = chk["interval"] if chk["enabled"] else watch.DEFAULT_INTERVAL
                    if self.job_state != "idle":
                        interval = max(interval, HEARTBEAT_BUSY)
                    next_probe = time.monotonic() + interval
                if self.shutdown.is_set():
                    break
                now2 = time.monotonic()
                if now2 - self._tick_at > SLEEP_GAP and not self.bye_at:       # ПК спал или процесс «замораживали»: окно очнётся не сразу
                    self.last_poll = now2
                self._tick_at = now2
                with self.lock:
                    purging = self.accounts and self.accounts.purging is not None
                    if not self.keep_running and self.window_gone(now2) and self.job_state == "idle" and not self.armed and not purging:
                        self.shutdown.set()
                        break
                if (self.login_state == "offline" and self.net["status"] in ("ok", "slow") and self.vault.load_secret()
                        and not self.offline.get("need_login")
                        and time.monotonic() - self.relogin_tried > 120):
                    threading.Thread(target=self._recover_from_offline, daemon=True).start()
                if self.armed and self.login_state == "ok" and self.net["status"] in ("ok", "slow"):
                    self._launch_armed()
                try:
                    self.auto_tick()
                except Exception as e:      # таймер не должен ронять светофор
                    self.rep.log(f"Автообновление: сбой таймера ({mo.describe_error(e)})", "warn")
                if (self.client and self.login_state == "ok" and self.job_state == "idle"
                        and not self.armed and self.net["status"] != "down"
                        and now2 >= self.structure_next and not self.structure_lock.locked()):
                    self.structure_next = now2 + 300
                    threading.Thread(target=self.refresh_course_structures, daemon=True).start()
                if time.monotonic() - self.cal_checked > CAL_WATCH_EVERY:     # напоминания о сроках: без сети, из сохранённого
                    self.cal_checked = time.monotonic()
                    threading.Thread(target=self.cal_watch_tick, daemon=True).start()
                if updater.due(self._upd_cfg()) and not self.upd_lock.locked():       # раз в сутки спросить GitHub о новой версии
                    threading.Thread(target=self.update_check, args=(False,), daemon=True).start()
                hours = int(self.settings.get("electives_watch_hours", 6) or 6)
                auto = cfg["auto"]
                electives_managed = auto["enabled"] and "electives" in auto["sections"]
                if (self.settings.get("electives_watch") and not electives_managed and self.job_state == "idle" and self._el_creds()
                        and time.monotonic() - self.electives_checked > hours * 3600):
                    self.electives_checked = time.monotonic()
                    threading.Thread(target=self.electives_refresh, daemon=True).start()
            except Exception as e:      # один сбой не должен навсегда остановить светофор, автообновление и напоминания
                log_error("сторож", e, self.rep)
            self.shutdown.wait(5)

    # ── таймер: упал / ожил и автообновление ──
    def watch_other(self) -> str:
        """Кто ещё (не это окно) ведёт таймер, например консольное слежение; пусто — никто."""
        h = watch.Lock(self.data_dir).holder()
        if h and h.get("token") != self.wlock.token and time.time() - float(h.get("ts") or 0) < watch.LOCK_STALE:
            return h.get("who") or "другая программа"
        return ""

    def watch_feed(self, status):
        """Результат очередной проверки → события «Moodle недоступен» / «снова работает» (если включены)."""
        cfg = watch.normalize(self.settings.get("watch"))["check"]
        self.tracker.down_after = cfg["down_after"]
        watch.record_check(self.data_dir, status, time.time())
        if self.watch_other():                 # таймер ведёт консоль — она сама сообщит, чтобы не было двух одинаковых уведомлений
            return
        evs = self.tracker.feed(status, time.time())
        for e in evs:
            self.rep.log("Moodle не отвечает." if e["type"] == "down"
                         else f"Moodle снова работает (не работал {watch.fmt_outage(e['outage'])}).")
        if evs:
            threading.Thread(target=self._watch_notify, args=(evs,), daemon=True).start()

    def _watch_notify(self, evs):
        try:
            mo.watch_notify(evs, self.settings, self.vault, self.rep, Path(self.settings.get("out_dir") or self.default_out))
        except Exception as e:
            self.rep.log(f"Уведомление о состоянии Moodle не отправлено: {mo.describe_error(e)}", "warn")

    def auto_ids(self, acfg) -> list:
        out = Path(self.settings.get("out_dir") or self.default_out)
        state_courses = {}
        if acfg["scope"] == "existing" and mo.fexists(out / mo.STATE_FILE):
            state_courses = mo.State(out / mo.STATE_FILE).data["courses"]
        return mo.pick_course_ids(acfg, self.courses, state_courses)

    def auto_tick(self):
        """Раз в 5 с: не пора ли запустить автообновление. Запускает только тот, кто держит замок (не консольное слежение)."""
        acfg = watch.normalize(self.settings.get("watch"))["auto"]
        if not acfg["enabled"]:
            if self.wlock_at > 0:
                self.wlock.release()
                self.wlock_at = -99.0
            self.auto_why = "выключено"
            return
        if set(acfg["sections"]) <= {"courses", "calendar"} and self.geo.get("warning") and not self.settings.get("no_geo_check"):
            self.auto_why = self.geo["warning"]
            return
        if time.monotonic() - self.wlock_at > 30:        # замок обновляем раз в полминуты
            if not self.wlock.acquire():
                self.wlock_at = -99.0
                self.auto_why = "слежение ведёт консольная программа"
                return
            self.wlock_at = time.monotonic()
        elif self.wlock_at < 0:
            return
        st = watch.load_state(self.data_dir)
        ns = self.net["status"]
        moodle_only = set(acfg["sections"]) <= {"courses", "calendar"}
        can_login = self.login_state == "ok" or bool(self.vault.load_secret())
        due, why = watch.auto_due(acfg, st["auto"], datetime.now(), moodle_ok=(ns != "down" if moodle_only else None),
                                  busy=self.job_state != "idle" or bool(self.armed),
                                  can_login=can_login or not moodle_only)
        self.auto_why = why
        if due:
            result = self.auto_run(scheduled=True, reason=why)
            if not result["ok"]:
                self.auto_why = result.get("error") or result.get("geo") or "запуск отложен"

    def auto_run(self, scheduled=False, reason="по таймеру") -> dict:
        acfg = watch.normalize(self.settings.get("watch"))["auto"]
        if not acfg["sections"]:
            return {"ok": False, "error": "Выберите хотя бы один раздел для автообновления."}
        with self.lock:
            if (set(acfg["sections"]) <= {"courses", "calendar"} and self.geo.get("warning")
                    and not self.settings.get("no_geo_check")):
                return {"ok": False, "geo": self.geo["warning"]}
            if scheduled and not acfg["enabled"]:
                return {"ok": False, "error": "выключено"}
            return self.start_job({"kind": "auto_sections", "config": acfg, "scheduled": scheduled, "reason": reason})

    def _auto_sections_job(self, params):
        cfg = params["config"]
        control = self.control
        failed, skipped, updated, partial = [], [], [], []
        sections = cfg["sections"]
        previous = watch.load_state(self.data_dir)["auto"]
        retrying = params["scheduled"] and watch.auto_retry(cfg, previous)
        pending = previous.get("pending_sections")
        if retrying and pending is not None:
            sections = [key for key in sections if key in pending]
        aborted = None
        try:
            watch.record_attempt(self.data_dir, time.time(), sections=sections, retry=retrying)
            if params["scheduled"]:
                self.rep.log(f"Автообновление: запускаю ({params['reason']}).")
            if params["scheduled"] and cfg["notify_start"] and not self.quiet_auto:
                mo.notify(mo.APP_NAME, "Автообновление началось.")
            for index, key in enumerate(sections):
                control.checkpoint()
                self.auto_section = label = watch.SECTIONS[key]
                self.auto_download_progress = (index, len(sections))
                self.rep.log(f"Автообновление · {label}")
                try:
                    result = self._auto_section(key, cfg)
                except mo.Stopped:
                    raise
                except Exception as e:
                    result = {"ok": False, "error": mo.describe_error(e)}
                if control.stopped:
                    raise mo.Stopped()
                if result.get("skip"):
                    skipped.append(label)
                elif result.get("ok"):
                    updated.append(label)
                elif result.get("partial"):
                    partial.append(key)
                else:
                    failed.append(key)
                watch.record_pending(self.data_dir, failed + partial + sections[index + 1:])
                if reason := result.get("error"):
                    self.rep.log(f"{label}: {reason}", "warn")
        except mo.Stopped:
            aborted = "stopped"
        except Exception as exc:
            self.rep.log(f"Сбой автообновления: {mo.describe_error(exc)}", "error")
            completed = set(updated) | set(skipped)
            failed.extend(key for key in sections
                          if key not in failed and key not in partial and watch.SECTIONS[key] not in completed)
        finally:
            if control.stopped:
                aborted = "stopped"
            parts = []
            if updated:
                parts.append("обновлено: " + ", ".join(updated))
            if skipped:
                parts.append("пропущено: " + ", ".join(skipped))
            if partial:
                parts.append("обновлено частично: " + ", ".join(watch.SECTIONS[key] for key in partial))
            if failed:
                parts.append("не удалось обновить: " + ", ".join(watch.SECTIONS[key] for key in failed))
            text = "Автообновление остановлено." if aborted else "Автообновление. " + (" · ".join(parts) or "Нет данных для обновления.")
            pending = failed + partial
            self.last_result = {"ok": not pending and not aborted, "text": text, "kind": "auto_sections",
                                "aborted": aborted, "partial": bool(partial or (updated and failed))}
            try:
                finished = datetime.now()
                watch.record_result(self.data_dir, not pending and not aborted, text, finished.timestamp(),
                                    pending_sections=pending if not aborted else [])
                self.rep.log(text)
                persisted = watch.load_state(self.data_dir)["auto"]
                nxt = watch.next_auto(watch.normalize(self.settings.get("watch"))["auto"], persisted, finished)
                if nxt:
                    self.rep.log(f"Автообновление: следующая попытка {nxt:%d.%m %H:%M}.")
            finally:
                self.auto_section = ""
                self.auto_download_progress = (0, 0)
                self._finish_course_job(not control.stopped)

    def _auto_section(self, key, cfg):
        if key in ("courses", "calendar", "schedule"):
            if key == "schedule":
                if not self.own_group():
                    return {"skip": True, "error": "выберите свою группу в расписании"}
                rng = self.settings.get("schedule_auto_range")
                self._schedule_job({"range": rng if rng in sched.AUTO_RANGES else "2weeks", "managed": True})
            else:
                if self.geo.get("warning") and not self.settings.get("no_geo_check"):
                    return {"ok": False, "error": self.geo["warning"]}
                if self.net["status"] == "down":
                    return {"ok": False, "error": "Moodle не отвечает"}
                if not self.client:
                    self.try_saved_login()
                if not self.client or self.login_state != "ok":
                    return {"skip": True, "error": "нужно войти в Moodle"}
                client = self.client
                was = client.no_wait
                client.no_wait = True
                try:
                    if key == "calendar":
                        self._calendar_job({"managed": True})
                    else:
                        client.control = self.control
                        self.courses = client.get_courses()
                        if self.settings.get("remember") or self.accounts:
                            self.save_offline_cache()
                        known_ids = {course.id for course in self.courses}
                        ids = [cid for cid in self.auto_ids(cfg) if cid in known_ids]
                        if not ids:
                            return {"skip": True, "error": "нет курсов для обновления"}
                        with self.lock:
                            self.job_kind = "auto"
                            self.active_course_ids = tuple(ids)
                        self._job({"auto": True, "sync": True, "course_ids": ids, "managed": True,
                                   "grades": "grades" in cfg["sections"], "zip": cfg["zip"]})
                        self.rep.finish_courses(self.last_result.get("aborted"))
                finally:
                    client.no_wait = was
                    client.control = self.idle_control
                    with self.lock:
                        self.job_kind = "auto_sections"
            if key == "courses" and self.last_result.get("failures") and self.last_result["ok"]:
                return {"partial": True}
            return {"ok": self.last_result["ok"], "error": "" if self.last_result["ok"] else self.last_result["text"]}
        if key == "search":
            r = self.search_start()
            if self.search_thread and self.search_thread.is_alive():
                while self.search_thread.is_alive():
                    if self.control.stopped:
                        self.search_ev.set()
                    self.search_thread.join(0.2)
                return self.search_last
            return self.search_last if r["ok"] else r
        if not (self._el_creds() or self._sso_cookies()):
            return {"skip": True, "error": "нужен сохранённый вход в личный кабинет"}
        return self.electives_refresh(control=self.control, notify=False) if key == "electives" else self.lk_refresh(control=self.control)

    def watch_info(self) -> dict:
        cfg = watch.normalize(self.settings.get("watch"))
        st = watch.load_state(self.data_dir)
        s = watch.summary(cfg, st, datetime.now(), self.net["status"])
        return {"cfg": cfg, "summary": s, "why": self.auto_why, "net": dict(self.net), "other": self.watch_other(),
                "scopes": watch.SCOPES, "sections": watch.SECTIONS, "intervals": list(watch.INTERVALS), "every": list(watch.EVERY), "days": list(watch.DAYS),
                "autostart": self.autostart_info()}

    def watch_save(self, cfg) -> dict:
        with self.lock:
            self.settings["watch"] = watch.normalize(cfg)
        self.save_settings()
        self.auto_why = ""
        self.probe_kick = True
        if self.settings["watch"]["auto"]["enabled"]:
            self.wlock_at = -99.0         # включили рубильник — сразу проверим замок и срок
        return {"ok": True, **self.watch_info()}

    def watch_audit(self) -> dict:
        """Ничего не качает: считает, сколько файлов из выбранных курсов уже на диске и скольких не хватает."""
        acfg = watch.normalize(self.settings.get("watch"))["auto"]
        ids = self.auto_ids(acfg)
        out = Path(self.settings.get("out_dir") or self.default_out)
        a = mo.audit_downloads(out, ids, int(self.settings.get("mode", 1)))
        names = {c.id: c.fullname for c in self.courses}
        rows = [{"id": int(k), "name": names.get(int(k)) or v["name"] or k, "files": v["files"], "missing": v["missing_files"]}
                for k, v in a["courses"].items()]
        return {"ok": True, "scope": len(ids), "files": a["files"], "missing": a["missing_files"], "empty": a["empty"],
                "has_state": a["has_state"], "courses": rows, "dir": str(out)}

    def android_info(self) -> dict:
        """Для окна на телефоне: где лежат материалы и видны ли они приложению «Файлы»."""
        out, home = Path(self.settings.get("out_dir") or self.default_out), Path.home()
        sh = android.shared_storage(home)
        suggest = android.default_materials(home, datadir.LEGACY_OUT) if sh else None
        if suggest and self.account_id != Accounts.LEGACY:
            suggest = suggest.with_name(f"{suggest.name}-{self.account_id[:8]}")
        info = {"out": str(out), "shared": bool(sh), "private_out": android.in_private_storage(out, home),
                "suggest": str(suggest) if suggest else "",
                "kind": "apk" if android.is_apk() else "termux"}
        if android.is_apk():
            info["battery_ok"] = android.battery_exempt()
        return info

    def android_action(self, name: str) -> dict:
        """Системные экраны Android, которые может открыть только приложение (.apk): доступ к файлам, батарея."""
        if not android.is_apk():
            return {"ok": False, "error": "это действие есть только в приложении для Android"}
        if name == "allfiles":
            return {"ok": android.request_all_files()}
        if name == "battery":
            return {"ok": android.request_battery()}
        return {"ok": False, "error": "неизвестное действие"}

    # ── выбор папки внутри программы: на телефоне нет системного окна, которое вернуло бы обычный путь (folders.py) ──
    def folder_roots(self) -> list:
        home = Path.home()
        return folders.roots(android.shared_storage(home), home)

    def folders_list(self, path: str = "") -> dict:
        """Что показать в окне «Выбор папки»: подпапки, «хлебные крошки», корни; открывается папка сохранения, если она годится."""
        roots = self.folder_roots()
        out = self.settings.get("out_dir") or ""
        r = folders.browse(str(path or ""), roots, start=out)
        home = Path.home()
        r["kind"] = "apk" if android.is_apk() else ("termux" if ANDROID else "other")
        r["need_access"] = bool(android.is_apk() and android.shared_storage(home) is None)
        current = folders.inside(out, roots) if out else None
        r["current"] = str(current) if current is not None else out
        return r

    def folders_new(self, parent: str, name: str) -> dict:
        try:
            new = folders.make_dir(str(parent or ""), name, self.folder_roots())
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "path": str(new)}

    def folders_use(self, path: str) -> dict:
        """«Выбрать эту папку»: проверяем, что в неё можно записывать, и записываем в настройки (как «…» на компьютере)."""
        p = folders.inside(str(path or ""), self.folder_roots())
        if p is None:
            return {"ok": False, "error": "Эту папку выбрать нельзя: откройте её из списка."}
        if not folders.probe_writable(p):
            return {"ok": False, "error": "В эту папку нельзя записывать — выберите другую."}
        if error := self.out_conflict(p):
            return {"ok": False, "error": error}
        with self.lock:
            self.settings["out_dir"] = str(p)
        self.save_settings()
        return {"ok": True, "path": str(p)}

    # ── слежение в фоне без окна (автозапуск Windows) ──
    def autostart_info(self) -> dict:
        if android.is_apk():      # приложение само запускает службу при включении телефона
            return {"supported": True, "kind": "apk-boot", "on": android.apk_autostart_get(), "path": "", "app_ready": True}
        if ANDROID:               # Termux:Boot запускает скрипты из ~/.termux/boot при включении телефона
            home = Path.home()
            p = android.boot_path(home)
            return {"supported": True, "kind": "termux-boot", "on": p.exists(), "path": str(p),
                    "app_ready": android.boot_dir(home).is_dir()}
        if os.name != "nt":       # Linux — файл в ~/.config/autostart, macOS — LaunchAgent (desktop.py)
            p = desktop.autostart_path(desktop.system(), Path.home(), os.environ)
            return {"supported": p is not None, "kind": desktop.kind_of(), "on": bool(p and p.exists()), "path": str(p or "")}
        p = watch.startup_path(os.environ)
        return {"supported": os.name == "nt", "kind": "windows", "on": bool(p and p.exists()), "path": str(p or "")}

    def _bg_command(self, *flags: str) -> list[str]:
        """Команда для фона (автозапуск, ночная синхронизация): собранный файл — сам (gui.py пропускает ключи консольной версии),
        исходники — Python и moodle_offline.py."""
        return desktop.program_command(mo.FROZEN, sys.executable, sys.executable, str(mo.APP_DIR / "moodle_offline.py"), *flags)

    def autostart_set(self, enabled: bool) -> dict:
        if android.is_apk():
            if not android.apk_autostart_set(enabled):
                return {"ok": False, "error": "не получилось сохранить настройку автозапуска"}
            return {"ok": True, **self.autostart_info()}
        if ANDROID:
            p = android.boot_path(Path.home())
            try:
                if enabled:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(android.boot_script([sys.executable, str(mo.APP_DIR / "moodle_offline.py"), "--watch", "-y"]), encoding="utf-8")
                    p.chmod(0o755)
                elif p.exists():
                    p.unlink()
            except OSError as e:
                return {"ok": False, "error": mo.describe_error(e)}
            return {"ok": True, **self.autostart_info()}
        if os.name != "nt":
            r = desktop.autostart_set(enabled, self._bg_command("--watch", "-y"), env=os.environ)
            if not r.get("ok"):
                return {"ok": False, "error": r.get("error") or "не получилось сохранить настройку автозапуска"}
            return {"ok": True, **self.autostart_info()}
        p = watch.startup_path(os.environ)
        if p is None:
            return {"ok": False, "error": "не нашёл папку автозагрузки Windows"}
        try:
            if enabled:
                if mo.FROZEN:
                    cmd = [sys.executable, "--watch", "-y"]
                else:
                    exe = Path(sys.executable)
                    quiet = exe.with_name("pythonw.exe")
                    cmd = [str(quiet if quiet.exists() else exe), str(mo.APP_DIR / "moodle_offline.py"), "--watch", "-y"]
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(watch.startup_script(cmd), encoding="utf-16")    # WSH читает Юникод только с BOM (иначе кириллица в пути ломается)
            elif p.exists():
                p.unlink()
        except OSError as e:
            return {"ok": False, "error": mo.describe_error(e)}
        return {"ok": True, **self.autostart_info()}

    def on_server_up(self):
        if self.login_state == "offline" and self.vault.load_secret() and not self.offline.get("need_login"):
            threading.Thread(target=self._recover_from_offline, daemon=True).start()
            return
        self._launch_armed()

    def _recover_from_offline(self):
        """Moodle ожил: входим по сохранённому входу, обновляем курсы и запускаем отложенную загрузку."""
        if time.monotonic() - self.relogin_tried < 20:
            return
        self.relogin_tried = time.monotonic()
        self.try_saved_login(True)
        if self.login_state == "ok":
            self._launch_armed()

    def _launch_armed(self):
        with self.lock:
            if not self.armed or self.job_state != "idle" or self.shutdown.is_set():
                return
            params, self.armed = self.armed, None
            result = self.start_job(params)
            if not result["ok"]:
                self.download_queue.clear()
                self.completed_course_ids.clear()
                self.rep.log(result["error"], "warn")
                return
            if result.get("armed"):
                return
        mo.notify(mo.APP_NAME, "Moodle снова доступен! Начинаю загрузку.")
        self.rep.log("Moodle снова доступен! Начинаю загрузку.")

    def check_geo(self):
        ip, cc, svc = mo.check_ip_country(bool(self.settings.get("use_system_proxy")))
        warn = ""
        if cc and cc != "RU":
            host = mo.urlparse(mo.normalize_base(self.settings.get("base_url"))).netloc
            warn = mo.GEO_WARNING.format(ip=ip, cc=cc, host=host)
        with self.lock:
            self.geo = {"ip": ip, "cc": cc, "checked": True, "warning": warn, "service": svc}
        return self.geo

    # ── вход ──
    def try_saved_login(self, from_offline=False):
        if not self.auth_lock.acquire(blocking=False):
            return
        try:
            if not self.shutdown.is_set():
                self._try_saved_login(from_offline)
        finally:
            self.auth_lock.release()

    def _try_saved_login(self, from_offline):
        if self.settings.get("remember") is False:
            return
        secret = self.vault.load_secret()
        if not secret:
            return
        base = secret.get("base_url") or self.settings.get("base_url")
        if not from_offline:
            self.login_state = "logging"
        try:
            client = self.new_client(base)
            client.no_wait = True          # при запуске не ждём сервер часами: нет сайта — открываемся офлайн
            if client.probe()[0] == "down":
                raise mo.NetworkDown("Moodle не отвечает")
            ok = False
            if secret.get("cookies"):
                client.import_cookies(secret["cookies"])
                ok = client.verify()
            if not ok and secret.get("username") and secret.get("password"):
                client.s.cookies.clear()
                client.login(secret["username"], secret["password"])
                ok = True
            if not ok:
                if from_offline:   # сайт ожил, но сохранённый вход устарел — остаёмся офлайн, просим войти
                    self.course_login_required()
                else:
                    self.login_state = "idle"
                    if self.OFFLINE_FILE.exists():
                        self.go_offline("сохранённый вход устарел — нажмите «Войти»")
                        self.offline["need_login"] = True
                return
            if secret.get("username") and secret.get("password"):
                client.creds = (secret["username"], secret["password"])
            try:
                self.save_client_login(client, secret.get("username", ""))
            except OSError:
                self.rep.log("Вход выполнен, но сохранённую сессию обновить не удалось.", "warn")
            self._after_login(client, secret.get("username", ""), remember=True)
            client.no_wait = False
            if from_offline:
                mo.notify(mo.APP_NAME, "Moodle снова доступен — вошёл, список курсов обновлён.")
        except Exception as e:
            net = isinstance(e, (mo.NetworkDown, mo.RetriesExhausted)) or "нет связи" in str(e) or "timed out" in str(e)
            if isinstance(e, (mo.LoginError, mo.SessionExpired)):
                self.course_login_required()
            elif net or from_offline:
                if self.login_state != "offline":
                    self.go_offline("Moodle недоступен" if net else f"вход не удался: {mo.describe_error(e)}")
            else:
                self.login_state = "idle"
            self.rep.log(f"Автовход не удался: {mo.describe_error(e)}", "warn")

    def login(self, base, username, password, remember, cookie=""):
        if not self.auth_lock.acquire(blocking=False):
            return {"ok": False, "error": "Дождитесь окончания входа в Moodle."}
        try:
            if self.shutdown.is_set() or self.job_state != "idle":
                return {"ok": False, "error": "Дождитесь окончания текущей задачи."}
            return self._login(base, username, password, remember, cookie)
        finally:
            self.auth_lock.release()

    def _login(self, base, username, password, remember, cookie):
        saved_user = self.settings.get("username") or ""
        saved_uid = self.settings.get("account_user_id") or ""
        base = mo.normalize_base(base)
        if self.accounts and ((saved_user or saved_uid) and base != mo.normalize_base(self.settings.get("base_url"))
                              or (saved_user and not cookie and username.casefold() != saved_user.casefold())):
            return {"ok": False, "error": "Это другой аккаунт. Выберите его или нажмите «Добавить аккаунт»."}
        previous_state = self.login_state
        self.login_state, self.login_error = "logging", ""
        try:
            dashboard = None
            client = self.new_client(base)
            if cookie:
                client.use_cookie_string(cookie)
                if not client.verify():
                    raise mo.LoginError("cookie недействителен или устарел")
            else:
                client.login(username, password)
            if self.accounts:
                dashboard, _ = client.page(client.base + "/my/")
                profile = dashboard.select_one('.usermenu a[href*="/user/profile.php?id="]')
                uid = parse_qs(urlparse(profile.get("href", "")).query).get("id", [""])[0] if profile else ""
                if saved_uid and uid != saved_uid and (cookie or uid or not saved_user):
                    raise mo.LoginError("Это другой аккаунт Moodle. Выберите его или добавьте отдельно.")
                if cookie and not saved_uid and (saved_user or self.OFFLINE_FILE.exists()):
                    raise mo.LoginError("Для повторного входа используйте логин и пароль. После этого можно снова войти по cookie.")
                if cookie and not uid:
                    raise mo.LoginError("Moodle не показал идентификатор аккаунта. Войдите по логину и паролю.")
                if self.accounts.find(client.base, username, uid, exclude=self.account_id):
                    raise mo.LoginError("Этот аккаунт уже добавлен. Выберите его в списке.")
                if uid:
                    self.settings["account_user_id"] = uid
                if cookie:
                    username = saved_user
            self.settings["base_url"] = client.base
            self.settings["username"] = username
            self.settings["remember"] = bool(remember)
            self.save_settings()
            warning = ""
            if remember:
                try:
                    self.save_client_login(client, username, password if not cookie else None)
                except OSError:
                    warning = "Вход выполнен, но устройство не смогло сохранить данные входа."
            else:
                self.vault.forget()
            self._after_login(client, username, remember, dashboard)
            return {"ok": True, **({"warning": warning} if warning else {})}
        except Exception as e:
            self.login_state = previous_state if previous_state in ("ok", "offline") else "error"
            self.login_error = mo.describe_error(e)
            hint = ""
            if "неверн" in self.login_error.lower() or "invalid" in self.login_error.lower():
                hint = ("Moodle пишет так и при неверном пароле, и при сбое формы входа. Проверьте вход на сайте в браузере. "
                        "Не пробуйте много раз подряд: после нескольких ошибок Moodle может временно заблокировать вход. "
                        "Пока можно войти по cookie (ссылка «Вход по cookie»). "
                        f"Диагностика без пароля сохранена в {self.data_dir / 'login_debug.txt'}")
            return {"ok": False, "error": self.login_error, "hint": hint}

    def save_client_login(self, client, username, password=None):
        secret = self.vault.load_secret()
        creds = getattr(client, "creds", None)
        if password is None and creds:
            username, password = creds
        if password is not None:
            secret["password"] = password
        self.vault.save_secret({**secret, "base_url": client.base, "username": username,
                                "cookies": client.export_cookies()})

    def _after_login(self, client, username, remember, dashboard=None):
        def save_cookies():
            with self.lock:
                if self.client is client and not self.shutdown.is_set() and self.settings.get("remember"):
                    self.save_client_login(client, self.settings.get("username", ""))
        client.on_cookies_changed = save_cookies
        self.client = client
        self.user_name = username
        try:
            if dashboard is None:
                dashboard, _ = client.page(client.base + "/my/")
            um = dashboard.select_one(".usermenu .usertext, .usermenu .login, .usertext")
            if um is not None and mo.clean_text(um.get_text(" ")):
                self.user_name = mo.clean_text(um.get_text(" "))
        except Exception:
            pass
        try:
            self._save_sso([{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path, "secure": bool(c.secure)}
                            for c in client.s.cookies if client.hostname not in (c.domain or "")])
        except Exception:
            pass
        self.courses = client.get_courses()
        self.login_state = "ok"
        self.offline = {"reason": "", "since": "", "cached": ""}
        if self.accounts:
            self.settings["account_name"] = self.user_name
            self.save_settings()
        if remember or self.accounts:
            self.save_offline_cache()
        self.rep.log(f"Вход выполнен. Курсов: {len(self.courses)}.")
        self.structure_next = 0.0

    # ── офлайн-режим: Moodle не работает, а программа — да ──
    @property
    def OFFLINE_FILE(self):
        return self.data_dir / "offline.json"

    def save_offline_cache(self):
        try:
            mo.fmkdir(self.data_dir)
            mo.write_text_atomic(self.OFFLINE_FILE, json.dumps({
                "user": self.user_name, "username": self.settings.get("username", ""),
                "base": self.client.base if self.client else self.settings.get("base_url"),
                "saved": datetime.now().strftime("%d.%m.%Y %H:%M"),
                "courses": [c.to_dict() for c in self.courses]}, ensure_ascii=False))
        except Exception:
            pass

    def load_offline_cache(self) -> dict:
        try:
            with mo.fopen(self.OFFLINE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def go_offline(self, reason="без входа"):
        """Показываем всё сохранённое: курсы (из кэша или из папки загрузок), файлы, расписание, элективы."""
        cache = self.load_offline_cache()
        courses = []
        for d in cache.get("courses", []):
            try:
                courses.append(mo.Course(**{k: v for k, v in d.items() if k in mo.Course.__dataclass_fields__}))
            except TypeError:
                pass
        if not courses:   # кэша нет — собираем карточки из уже скачанного
            self.adopt_courses(force=True)
            out = Path(self.settings.get("out_dir") or self.default_out)
            try:
                with mo.fopen(out / mo.STATE_FILE, "r", encoding="utf-8") as f:
                    for cid, sc in (json.load(f).get("courses") or {}).items():
                        if str(cid).isdigit():
                            courses.append(mo.Course(id=int(cid), fullname=sc.get("name") or Path(sc.get("dir") or str(cid)).name))
            except (OSError, ValueError):
                pass
        with self.lock:
            if self.login_state == "ok":
                return
            self.courses = courses
            self.user_name = cache.get("user") or self.settings.get("username", "")
            self.offline = {"reason": reason, "since": datetime.now().strftime("%H:%M"), "cached": cache.get("saved", "")}
            self.login_state = "offline"
        self.rep.log(f"Офлайн-режим ({reason}): курсов в сохранённом списке — {len(courses)}.")

    def logout(self):
        if not self.auth_lock.acquire(blocking=False):
            return {"ok": False, "error": "Дождитесь окончания входа в Moodle."}
        try:
            with self.lock:
                if self.job_state != "idle" or self.armed:
                    return {"ok": False, "error": "Дождитесь завершения загрузки или остановите её."}
                self.vault.forget()
                self.settings.pop("remember", None)
                self.save_settings()
                self.client, self.courses, self.login_state, self.user_name = None, [], "idle", ""
                self._iot_tok = None
                return {"ok": True}
        finally:
            self.auth_lock.release()

    def course_login_required(self):
        with self.lock:
            courses, user = self.courses, self.user_name
            self.client = None
            self.login_state = "idle"
            self.go_offline("сессия Moodle истекла — нажмите «Войти»")
            if courses:
                self.courses, self.user_name = courses, user
            self.offline["need_login"] = True
            self.armed = None
            self.download_queue.clear()
            self.completed_course_ids.clear()

    # ── курсы ──
    def adopt_courses(self, force=False) -> list:
        """Курсы, которые лежат в папке сохранения, но не записаны в состояние (после «Переноса данных» или копирования папки),
        записываем в него. Недорого (читается только список папок), поэтому проверяем не чаще раза в полминуты и не во время
        загрузки: у неё своя копия состояния, и она его перезапишет."""
        now = time.monotonic()
        if not force and (self.job_state != "idle" or now - getattr(self, "_adopt_at", -1e9) < 30):
            return []
        self._adopt_at = now
        try:
            added = mo.adopt_courses(Path(self.settings.get("out_dir") or self.default_out))
        except Exception as e:       # необязательная починка: не должна ломать список курсов
            self.rep.log(f"Курсы из папки сохранения не добавлены в список: {mo.describe_error(e)}", "warn")
            return []
        if added:
            self.rep.log(f"В память программы добавлены курсы из папки сохранения: {len(added)}.")
        return added

    def course_list(self):
        self.adopt_courses()
        out = Path(self.settings.get("out_dir") or self.default_out)
        state_courses = {}
        try:
            with mo.fopen(out / mo.STATE_FILE, "r", encoding="utf-8") as f:
                state_courses = json.load(f).get("courses", {})
        except (OSError, ValueError):
            pass
        res = []
        grades = (mo.load_grades(out).get("courses") or {})
        for c in self.courses:
            d = c.to_dict()
            d["grade"] = (grades.get(str(c.id)) or {}).get("grade", "")
            sc = state_courses.get(str(c.id)) or {}
            d["downloaded"] = sc.get("files", 0)
            d["updated"] = sc.get("updated", "")
            d["dir"] = sc.get("dir", "")
            d["image"] = c.image if c.image.startswith("data:") else (f"/api/cover?id={c.id}" if c.image else "")
            res.append(d)
        return res

    def cover(self, cid):
        c = next((c for c in self.courses if c.id == cid), None)
        if not c or not c.image or c.image.startswith("data:"):
            return None
        cache = self.data_dir / "covers"
        p = cache / f"{cid}.bin"
        meta = cache / f"{cid}.type"
        if p.exists() and meta.exists():
            return p.read_bytes(), meta.read_text()
        if self.job_state != "idle" or not self.client:
            return None   # во время загрузки обложки не качаем — меньше нагрузки на сервер
        try:
            data, ctype = self.client.fetch_bytes(c.image, kind="image", limit=3 * 1024 * 1024)
        except Exception:
            return None
        cache.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        meta.write_text(ctype)
        return data, ctype

    # ── просмотр курса «как на сайте» ──
    @staticmethod
    def merge_course_structure(saved, fresh):
        """Добавить обновлённое оглавление, сохранив ссылки на уже скачанное."""
        old_sections = {section["number"]: section for section in saved["sections"]}
        old_items = {item["key"]: item for section in saved["sections"] for item in section["items"]}
        seen = set()
        sections = []
        for section in fresh["sections"]:
            items = []
            for item in section["items"]:
                key = item["key"]
                seen.add(key)
                items.append({**old_items.get(key, {}), **item,
                              "structure_only": key not in old_items,
                              "files": old_items.get(key, {}).get("files", [])})
            sections.append({**section, "items": items})
        # Moodle может скрыть раздел или снять материал с сайта. Копии остаются в оглавлении.
        by_number = {section["number"]: section for section in sections}
        for number, old in old_sections.items():
            remaining = [item for item in old["items"] if item["key"] not in seen and item.get("files")]
            if remaining:
                section = by_number.get(number)
                if section is None:
                    sections.append({**old, "items": remaining})
                else:
                    section["items"].extend(remaining)
        return {**saved, "sections": sections, "structure_updated": fresh["updated"]}

    def refresh_course_structures(self):
        """Фоновое оглавление всех курсов. Сессия отдельная, вложения не загружаются."""
        if not self.structure_lock.acquire(blocking=False):
            return
        try:
            source = self.client
            if not source or self.login_state != "ok":
                return
            client = self.new_client(source.base)
            client.no_wait = True
            client.rep = mo.Reporter()
            with client.s, client._probe_s:
                client.import_cookies(source.export_cookies())
                for course in list(self.courses):
                    if (self.shutdown.is_set() or self.client is not source or self.job_state != "idle"
                            or self.armed or self.login_state != "ok"):
                        break
                    cache = self.data_dir / "structure" / f"{course.id}.json"
                    try:
                        if cache.is_file() and time.time() - cache.stat().st_mtime < 86400:
                            continue
                        self.fetch_course_structure(client, mo.Course(**course.to_dict()), cache)
                    except (mo.SessionExpired, mo.NetworkDown, mo.RetriesExhausted, mo.Stopped):
                        break
                    except (mo.MoodleError, OSError, ValueError):
                        continue
        finally:
            self.structure_lock.release()

    def course_structure(self, cid: int, live=False):
        if not live:
            self.adopt_courses()
        out = Path(self.settings.get("out_dir") or self.default_out)
        sc = {}
        try:
            with mo.fopen(out / mo.STATE_FILE, "r", encoding="utf-8") as f:
                sc = json.load(f).get("courses", {}).get(str(cid)) or {}
        except (OSError, ValueError):
            pass
        cache = self.data_dir / "structure" / f"{cid}.json"
        if live:
            if not self.client:
                return {"error": "Для обновления оглавления войдите в Moodle."}
            if self.job_state != "idle":
                return {"error": "Обновление оглавления доступно после завершения загрузки."}
            known = next((c for c in self.courses if c.id == cid), None)
            course = mo.Course(**known.to_dict()) if known else mo.Course(id=cid)
            try:
                with self.reader_lock, self._no_wait():
                    fresh = self.fetch_course_structure(self.client, course, cache)
            except Exception as e:
                return {"error": mo.describe_error(e)}
        else:
            fresh = None
        if sc.get("dir"):
            try:
                index = out / sc["dir"] / ".course.json"
                with mo.fopen(index, "r", encoding="utf-8") as f:
                    d = json.load(f)
                d["downloaded"] = True
                try:
                    if fresh is not None or cache.stat().st_mtime > index.stat().st_mtime:
                        d = self.merge_course_structure(d, fresh if fresh is not None else
                                                        json.loads(cache.read_text(encoding="utf-8")))
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                try:
                    res = reserve.versions(out / sc["dir"])
                    if res:
                        d["reserve"] = res
                except OSError:
                    pass
                return d
            except (OSError, ValueError):
                pass
        if fresh is not None:
            return fresh
        if cache.exists():
            try:
                d = json.loads(cache.read_text(encoding="utf-8"))
                d["downloaded"] = False
                return d
            except (OSError, ValueError):
                pass
        if not self.client:
            return {"error": "Moodle сейчас недоступен — этот курс ещё не открывался и не скачивался. "
                             "Как только сайт оживёт, программа войдёт сама." if self.login_state == "offline"
                    else "нужно войти в Moodle"}
        if self.job_state != "idle":
            return {"error": "идёт загрузка — структуру курса покажу, когда она закончится"}
        known = next((c for c in self.courses if c.id == cid), None)
        course = mo.Course(**known.to_dict()) if known else mo.Course(id=cid)
        try:
            with self.reader_lock, self._no_wait():
                return self.fetch_course_structure(self.client, course, cache)
        except Exception as e:
            return {"error": mo.describe_error(e)}

    def fetch_course_structure(self, client, course, cache):
        client.parse_course(course)
        mo.classify_course(course)
        d = {"id": course.id, "fullname": course.fullname, "url": course.url, "category": course.category, "dir": "",
             "updated": datetime.now().strftime("%d.%m.%Y %H:%M"), "sections": [
                 {"number": s.number, "name": s.name, "restriction": s.restriction, "summary": s.summary, "items": [
                     {"key": it.key, "name": it.name, "modtype": it.modtype, "kind": it.kind, "url": it.url,
                      "description": it.description, "context": it.context, "online_only": it.online_only, "files": [],
                      "done": it.done, "restriction": it.restriction, "external": it.external}
                     for it in s.items]} for s in course.sections]}
        mo.write_text_atomic(cache, json.dumps(d, ensure_ascii=False))
        d["downloaded"] = False
        return d

    # ── читалка: открыть страницу/файл элемента курса внутри программы ──
    READER_TTL = 600           # свежая копия страницы (сек): внутри этого срока повторно не ходим на сайт
    READER_INLINE = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "application/pdf", "text/plain")

    def _reader_host(self) -> str:
        base = self.client.base if self.client else (self.settings.get("base_url") or "https://do.sevsu.ru")
        return mo.urlparse(mo.normalize_base(base)).netloc.lower()

    def _reader_online(self) -> bool:
        return bool(self.client) and self.job_state == "idle" and self.login_state != "offline"

    def reader_page(self, url, live=False):
        host = self._reader_host()
        url = reader.norm_url(url or "")
        if not reader.same_site(url, host):
            return {"ok": False, "error": "это адрес не с сайта Moodle — откройте его в браузере"}
        cached = reader.load(self.data_dir, url)

        def from_cache(note):
            d = dict(cached, ok=True, cached=True, note=note)
            d["saved"] = datetime.fromtimestamp(cached["ts"]).strftime("%d.%m.%Y %H:%M")
            return d
        online = self._reader_online()
        if cached and not live and (not online or time.time() - cached["ts"] < self.READER_TTL):
            return from_cache("" if online else "нет связи с Moodle — показана сохранённая копия")
        if not online:
            if self.login_state == "offline" and self.offline.get("need_login"):
                return {"ok": False, "error": "Сессия Moodle истекла. Войдите снова, чтобы открыть эту страницу. "
                                              "Уже скачанные материалы доступны в курсе."}
            why = "идёт загрузка" if self.job_state != "idle" else "Moodle сейчас недоступен"
            return {"ok": False, "error": f"{why}, а эта страница здесь ещё не открывалась. Откройте её, когда будет связь, — "
                                           "копия сохранится и потом будет читаться без интернета."}
        with self.reader_lock, self._no_wait():
            try:
                for attempt in (1, 2):
                    r, final = self.client.fetch_internal(url, kind="page", stream=True)
                    ct = (r.headers.get("Content-Type") or "").lower()
                    if ct and "html" not in ct:                  # по адресу лежит файл, а не страница
                        name = self._reader_name(r, final)
                        r.close()
                        return {"ok": True, "file": final, "name": name, "ct": ct.split(";")[0]}
                    text = mo.MoodleClient._text(r)
                    r.close()
                    if 'id="page-login-index"' in text and attempt == 1 and self.client.relogin():
                        continue
                    break
                if 'id="page-login-index"' in text:
                    raise mo.SessionExpired("сессия истекла, требуется вход")
            except mo.ExternalLink as e:
                return {"ok": True, "external": e.url}
            except Exception as e:
                msg = mo.describe_error(e)
                if cached:
                    return from_cache(f"не удалось обновить ({msg}) — показана сохранённая копия")
                return {"ok": False, "error": msg}
        rec = reader.render(text, final, host)
        reader.save(self.data_dir, url, rec)
        rec = dict(rec, ok=True, cached=False, url=url, note="")
        rec["saved"] = datetime.now().strftime("%d.%m.%Y %H:%M")
        return rec

    @contextlib.contextmanager
    def _no_wait(self):
        """Читалка не ждёт «оживания» сайта часами, как загрузка: сайт не отвечает — сразу говорим и показываем копию."""
        c = self.client
        old = c.no_wait if c else False
        if c:
            c.no_wait = True
        try:
            yield
        finally:
            if c:
                c.no_wait = old

    @staticmethod
    def _reader_name(r, url) -> str:
        cd = r.headers.get("Content-Disposition") or ""
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)"?', cd, re.I)
        name = unquote(m.group(1)) if m else unquote(mo.urlparse(url).path.rsplit("/", 1)[-1])
        return mo.safe_name(name) or "файл"

    def reader_file_open(self, url):
        """Файл/картинка этого Moodle для показа. → {"error"} | {"path", "ct"} (из кэша) | {"resp", "ct", "name", "cache"}."""
        host = self._reader_host()
        url = reader.norm_url(url or "")
        if not reader.same_site(url, host):
            return {"error": "адрес не с сайта Moodle", "code": 400}
        ip = reader.image_path(self.data_dir, url)
        if ip.is_file():
            try:
                return {"path": ip, "ct": ip.with_name(ip.name + ".ct").read_text(encoding="utf-8").strip() or "image/png", "name": ip.name}
            except OSError:
                pass
        if not self._reader_online():
            return {"error": "файл не сохранён, а Moodle сейчас недоступен", "code": 503}
        return {"url": url}

    def reader_file_fetch(self, url):
        """Запрашивает файл у Moodle (под замком читалки). → (ответ, тип, имя) или бросает исключение."""
        r, final = self.client.fetch_internal(url, kind="image" if url.lower().split("?")[0].endswith(
            (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")) else "file", stream=True)
        ct = (r.headers.get("Content-Type") or "application/octet-stream").split(";")[0].strip().lower()
        return r, ct, self._reader_name(r, final)

    # ── обновление самой программы ──
    def _upd_cfg(self) -> dict:
        return updater.normalize(self.settings.get("update"))

    def _upd_kind(self) -> str:
        return updater.kind(frozen=bool(getattr(sys, "frozen", False)), apk=android.is_apk(), android=ANDROID)

    def _exe_path(self) -> str:
        return os.path.abspath(sys.executable)

    def update_status(self) -> dict:
        st = updater.status(self._upd_cfg(), mo.VERSION, self._upd_kind())
        lt = st.get("latest") or {}
        can = False
        if st["newer"] and lt.get("asset_url") and lt.get("sha_url"):
            if st["kind"] == "apk":
                can = bool(android.update_path())
            elif st["kind"] in updater.CAN_SWAP:
                exe = self._exe_path()
                can = updater.can_write_next_to(exe)
        with self.lock:
            inst = dict(self.upd_install)
        return {"ok": True, **st, "can_install": can, "install": inst}

    def update_install_start(self) -> dict:
        """Скачать и проверить обновление. Установка запускается отдельной кнопкой."""
        st = self.update_status()
        if not st["can_install"]:
            return {"ok": False, "error": "Обновление из программы недоступно. Скачайте файл вручную на странице версии."}
        with self.lock:
            if self.upd_install["state"] in ("downloading", "ready", "applying"):
                return {"ok": True, "install": dict(self.upd_install)}
            self.upd_install = {"state": "downloading", "done": 0, "total": 0, "error": "", "version": st["latest"]["version"]}
        threading.Thread(target=self._update_install_job, args=(st["latest"],), daemon=True).start()
        return {"ok": True, **self.update_status()}

    def _update_file(self, kind: str) -> Path:
        if kind == "apk":
            path = android.update_path()
            if not path:
                raise updater.UpdateError("не удалось открыть кэш для обновления Android")
            return Path(path)
        return Path(updater.new_path(self._exe_path()))

    def _update_install_job(self, lt: dict) -> None:
        kind = self._upd_kind()
        proxy = bool(self.settings.get("use_system_proxy", True))

        def prog(done, total):
            with self.lock:
                self.upd_install["done"], self.upd_install["total"] = done, total

        try:
            dest = self._update_file(kind)
            dest.parent.mkdir(parents=True, exist_ok=True)
            sha = updater.fetch_expected_sha(lt.get("sha_url", ""), mo.VERSION, proxy)
            updater.download_verified(lt["asset_url"], dest, sha, int(lt.get("size") or 0), progress=prog,
                                      stop=lambda: self.shutdown.is_set(), current=mo.VERSION, use_system_proxy=proxy,
                                      magic=updater.MAGIC[kind])
            with self.lock:
                self.upd_install["state"] = "ready"
            button = "Установить обновление" if kind == "apk" else "Перезапустить и обновить"
            self.rep.log(f"Новая версия {lt['version']} скачана и проверена. Нажмите «{button}».")
        except updater.UpdateError as e:
            with self.lock:
                self.upd_install = {"state": "error", "done": 0, "total": 0, "error": str(e), "version": lt.get("version", "")}
            self.rep.log(f"Обновление не скачалось: {e}", "warn")
        except Exception as e:                                        # noqa: BLE001 — любая неожиданность не должна оставить «скачиваю…» навсегда
            with self.lock:
                self.upd_install = {"state": "error", "done": 0, "total": 0, "error": f"{type(e).__name__}: {e}", "version": lt.get("version", "")}
            self.rep.log(f"Обновление не скачалось: {type(e).__name__}: {e}", "warn")

    def update_restart(self) -> dict:
        """Открыть установщик Android или заменить файл программы и запустить новую версию."""
        with self.lock:
            if self.upd_install["state"] == "applying":
                return {"ok": False, "error": "Обновление уже запускается"}
            if self.upd_install["state"] != "ready":
                return {"ok": False, "error": "Новая версия ещё не скачана"}
            self.upd_install["state"] = "applying"

        kind = self._upd_kind()
        try:
            dest = self._update_file(kind)
            if not dest.is_file():
                raise updater.UpdateError("скачанный файл исчез. Нажмите «Обновить сейчас», чтобы скачать его снова.")
            if kind == "apk":
                result = android.install_update()
                if not result:
                    raise updater.UpdateError("не удалось открыть установщик Android. Можно скачать APK вручную.")
                with self.lock:
                    self.upd_install["state"] = "ready"
                return {"ok": True, "android_install": result}
            exe = self._exe_path()
            updater.swap_exe(exe, dest)
            updater.launch(exe)
        except (OSError, updater.UpdateError) as e:
            with self.lock:
                self.upd_install.update(state="error", error=str(e))
            return {"ok": False, "error": str(e)}
        self.rep.log("Перезапускаюсь в новую версию…")
        self.closing = "update"                   # окно увидит это и дождётся, пока новая копия займёт место
        self.closing_why = "update"
        if self.control:
            self.control.stop()                   # идущая загрузка останавливается сразу

        def _bye():
            # Новая копия стартует несколько секунд, а потом сама просит эту закрыться (/api/quit): окно в этот момент закрывается
            # само и открывается её окно. Если она так и не пришла (не запустилась) — не висим вечно и закрываемся сами.
            self.shutdown.wait(25)
            self.shutdown.set()
        threading.Thread(target=_bye, daemon=True).start()
        return {"ok": True}

    def restart_cmd(self) -> list:
        """Чем запустить программу заново: сам .exe или тот же Python с этим файлом (так же, как делает Запустить.bat)."""
        if getattr(sys, "frozen", False):
            return [os.path.abspath(sys.executable)]
        return [sys.executable, str(Path(__file__).resolve())]

    def restart(self) -> dict:
        """Перезапуск программы по кнопке: запускаем новую копию с пометкой «перезапуск», она просит эту закрыться (/api/quit),
        окно этой копии закрывается само, открывается окно новой. Работает, пока эта копия жива (даже если окно ждёт ответа);
        «мёртвую» программу окно запустить не может — для этого она должна быть запущена как-то снаружи."""
        if ANDROID:
            return {"ok": False, "error": "На телефоне перезапуска нет: закройте приложение и откройте снова."}
        cmd = self.restart_cmd()
        try:
            updater.launch_cmd(cmd, cwd=os.path.dirname(cmd[-1]) or None, extra_env={"MOODLE_OFFLINE_RESTART": "1"})
        except updater.UpdateError as e:
            return {"ok": False, "error": "Не получилось перезапустить: " + str(e)}
        self.rep.log("Перезапускаюсь…")
        self.closing = "restart"                  # окно увидит это и дождётся, пока новая копия займёт место
        self.closing_why = "restart"

        def _wait():
            # Новая копия стартует несколько секунд, потом сама просит эту закрыться (/api/quit). Не пришла — не закрываемся: лучше остаться, чем потерять программу.
            if not self.shutdown.wait(40):
                self.closing = self.closing_why = ""
                self.rep.log("Перезапуск не получился: новая копия не ответила. Работаю как раньше.", "warn")
        threading.Thread(target=_wait, daemon=True).start()
        return {"ok": True}

    def update_brief(self) -> dict:
        """Для общего состояния окна: без сети, только «есть ли новая версия»."""
        st = updater.status(self._upd_cfg(), mo.VERSION, self._upd_kind())
        lt = st.get("latest") or {}
        return {"newer": bool(st["newer"] and not st["skipped"]), "version": lt.get("version", ""), "tag": lt.get("tag", "")}

    def update_check(self, manual=True) -> dict:
        """Спросить GitHub о последней версии. manual=False — по таймеру: тогда о новой версии скажет уведомление."""
        if not self.upd_lock.acquire(blocking=False):
            return self.update_status()
        try:
            k = self._upd_kind()
            cfg = updater.run_check(self._upd_cfg(), mo.VERSION, k,
                                    fetch=updater.fetch_latest)
            st = updater.status(cfg, mo.VERSION, k)
            if updater.should_notify(cfg, st):
                cfg["notified"] = st["latest"]["tag"]
                if not manual:
                    mo.notify(mo.APP_NAME, updater.notice_text(st))
                    self.rep.log(f"Вышла новая версия {st['latest']['version']} (у вас {mo.VERSION}).")
            with self.lock:
                self.settings["update"] = cfg
            self.save_settings()
            return {"ok": True, **st}
        finally:
            self.upd_lock.release()

    def update_settings(self, b: dict) -> dict:
        with self.lock:
            cfg = self._upd_cfg()
            if "auto" in b:
                cfg["auto"] = bool(b["auto"])
            if "every" in b:
                try:
                    h = int(b["every"])
                except (TypeError, ValueError):
                    h = 0
                if h in updater.EVERY_HOURS:
                    cfg["every"] = h
            if "skip" in b:                     # пропустить версию (tag) или снять пропуск (пустая строка)
                cfg["skip"] = str(b["skip"] or "")
            self.settings["update"] = cfg
        self.save_settings()
        return self.update_status()

    # ── расписание ──
    def settings_reset(self, b) -> dict:
        """«Настройки» → «Сброс». what=view — только вид окна; all — ещё и настройки программы (кроме uistate.RESET_KEEP).
        Перед сбросом настроек программы копия кладётся в settings.json.before-reset (вернуть — переименовать обратно)."""
        what = b.get("what")
        if what not in ("view", "all"):
            return {"ok": False, "error": "неизвестно, что сбрасывать"}
        dropped = []
        if what == "all":
            with self.lock:
                try:
                    mo.write_text_atomic(self.data_dir / "settings.json.before-reset",
                                         json.dumps(self.settings, ensure_ascii=False, indent=2), durable=True)
                except OSError as e:
                    return {"ok": False, "error": "не удалось сохранить копию настроек: " + mo.describe_error(e)}
                new, dropped = uistate.reset_settings(self.settings)
                new.setdefault("base_url", mo.DEFAULT_URL)
                new.setdefault("mode", 1)
                new.setdefault("out_dir", str(self.default_out))
                self.settings = new
                self.save_settings()
            self.rep.log(f"Настройки программы сброшены по умолчанию ({len(dropped)} шт.); копия — settings.json.before-reset")
        r = self.ui.reset()
        if not r.get("ok"):
            return r
        return {"ok": True, "reset": dropped}

    def own_group(self) -> str:
        """Своя группа. Раньше, пока её не выбрали, подставлялась группа автора программы (ИБ/б-25-2-о) — у всех новых
        пользователей. Теперь пусто, пока не выбрали; у старых установок группа берётся из уже сохранённого расписания."""
        g = self.settings.get("schedule_group")
        if g or "schedule_group" in self.settings:      # пустая строка — человек сам очистил поле
            return g or ""
        try:
            g = sched.saved_group(self._out() / sched.SCHEDULE_DIR)
        except Exception:
            g = ""
        if g:
            with self.lock:
                self.settings["schedule_group"] = g
                self.save_settings()
        return g

    def schedule_status(self):
        out = Path(self.settings.get("out_dir") or self.default_out)
        st = self.settings
        slug = self.own_group()
        gname = sched.group_name(slug) if slug else ""
        catalog = sched.source_catalog(st)
        info = {"group": slug, "group_name": gname, "need_group": not slug,
                "sources": sched.selected_sources(st, catalog),
                "order": list(catalog), "short": {k: v["short"] for k, v in catalog.items()},
                "auth": {k: bool(v.get("auth")) for k, v in catalog.items()},
                "has_creds": bool(self._el_creds() or self._sso_cookies()),
                "username": st.get("username") or "",
                "urls": {k: v["url"] for k, v in catalog.items()},
                "titles": {k: v["title"] for k, v in catalog.items()},
                "sites": sched.source_sites(slug, catalog),
                "pdf": bool(st.get("schedule_pdf", True)), "auto": bool(st.get("schedule_auto", True)),
                "auto_range": st.get("schedule_auto_range") if st.get("schedule_auto_range") in sched.AUTO_RANGES else "2weeks",
                "published_until": "", "saved": False, "count": 0, "updated": "", "first": "", "last": "", "dir": sched.SCHEDULE_DIR,
                "excel": self.excel_status()}
        try:
            sched.refresh_viewer(out / sched.SCHEDULE_DIR)      # после обновления программы страница сама получает новый вид
            for pr in book.list_profiles(out, slug or "own")[1:]:        # …и у чужих расписаний тоже
                sched.refresh_viewer(out / Path(*pr["dir"].split("/")))
        except Exception:
            pass
        try:
            with mo.fopen(out / sched.SCHEDULE_DIR / "schedule.json", "r", encoding="utf-8") as f:
                d = json.load(f)
            ls = d.get("lessons", [])
            info.update(saved=True, count=sched.count_lessons(ls), updated=d.get("meta", {}).get("generated", ""),
                        first=ls[0]["date"] if ls else "", last=ls[-1]["date"] if ls else "")
            pub = d.get("meta", {}).get("published_until", "")
            if pub and pub < sched.semester_end(date.today()).isoformat():   # показываем, только если сайт выложил не весь семестр
                info["published_until"] = pub
            saved = sched.saved_group(out / sched.SCHEDULE_DIR)
            if slug and saved and not sched.same_group(saved, slug):   # группу сменили, а скачано ещё расписание прежней
                info["stale_group"] = d.get("meta", {}).get("group") or sched.group_name(saved) or saved
                info["published_until"] = ""
        except (OSError, ValueError, KeyError, IndexError):
            pass
        try:
            own_title = gname or slug or "Моя группа"         # название выбранной группы, а не то, что лежит в старом файле
            info["profiles"] = book.list_profiles(out, slug or "own", own_title)    # своё + чужие (история), для переключателя
        except Exception:
            info["profiles"] = []
        info["android_share"] = bool(ANDROID)
        return info

    def schedule_personal_login(self, b):
        username, password = b.get("username"), b.get("password")
        if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
            return {"ok": False, "error": "Введите логин и пароль СевГУ"}
        if "timetable" not in sched.source_catalog(self.settings):
            return {"ok": False, "error": "Восстановите источник личного расписания в настройках"}
        if not self.own_group():
            return {"ok": False, "need_group": True, "error": "Сначала выберите свою группу"}
        return self.start_job({"kind": "schedule", "personal_creds": (username.strip(), password),
                               "range": b.get("range", "2weeks"), "from": b.get("from"), "to": b.get("to")})

    def schedule_change_source(self, b):
        key = b.get("id", "")
        if not isinstance(key, str):
            return {"ok": False, "error": "Источник не найден"}
        with self.lock:
            if self.job_state != "idle":
                return {"ok": False, "error": "Дождитесь окончания текущей загрузки"}
            updated = dict(self.settings)
            try:
                sched.change_source_settings(updated, b.get("action"), key, b.get("name", ""), b.get("url", ""))
            except ValueError as e:
                return {"ok": False, "error": str(e)}
            for name in sched.SOURCE_SETTINGS:
                self.settings.pop(name, None)
                if name in updated:
                    self.settings[name] = updated[name]
            self.save_settings()
            root = self._out() / sched.SCHEDULE_DIR
            group = sched.saved_group(root)
            if group and (root / "schedule.json").is_file():
                sched.build_outputs(root, group, catalog=sched.source_catalog(self.settings))
                self._cal_badge_at = -99.0
        return {"ok": True}

    # ── чужие расписания, история, файл для друзей ──
    def _out(self) -> Path:
        return Path(self.settings.get("out_dir") or self.default_out)

    def other_save(self, b):
        """Добавить чужую группу (или обновить уже добавленную) и сразу скачать её расписание."""
        text = (b.get("group") or "").strip()
        if not text:
            return {"ok": False, "error": "укажите группу"}
        slug = sched.resolve_group(text)
        own = self.own_group()
        if not book.valid_slug(slug):
            return {"ok": False, "error": "не понял код группы — выберите её из списка СевГУ или напишите как на сайте (ИБ/б-25-1-о)"}
        if own and sched.same_group(slug, own):
            return {"ok": False, "error": "это ваша группа — её расписание настраивается в блоке «Группа и источники»"}
        sources = [x for x in (b.get("sources") or ["schedule"]) if x in ("schedule", "excel")] or ["schedule"]
        out = self._out()
        book.ensure_profile(out, slug, sched.group_name(slug) or text)
        book.write_profile(book.profile_dir(out, slug), sources=sources)
        book.touch(out, slug)
        r = self.start_job({"kind": "schedule", "profile": slug, "sources": sources, "range": b.get("range", "semester"),
                            "from": b.get("from"), "to": b.get("to")})
        return {**r, "slug": slug} if isinstance(r, dict) else r

    def other_refresh(self, b):
        slug = b.get("slug") or ""
        if not book.valid_slug(slug) or not (book.profile_dir(self._out(), slug)).is_dir():
            return {"ok": False, "error": "такого расписания нет"}
        book.touch(self._out(), slug)
        return self.start_job({"kind": "schedule", "profile": slug, "range": b.get("range", "semester")})

    def other_flags(self, b):
        slug = b.get("slug") or ""
        if not book.valid_slug(slug) or not (book.profile_dir(self._out(), slug)).is_dir():
            return {"ok": False, "error": "такого расписания нет"}
        kw = {}
        if "auto" in b:
            kw["auto"] = bool(b["auto"])
        if "sources" in b:
            kw["sources"] = [x for x in (b["sources"] or []) if x in ("schedule", "excel")] or ["schedule"]
        book.write_profile(book.profile_dir(self._out(), slug), **kw)
        return {"ok": True}

    def other_delete(self, b):
        try:
            ok = book.delete_profile(self._out(), b.get("slug") or "")
        except book.BookError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": ok, "error": "" if ok else "не удалось удалить — закройте файлы расписания и повторите"}

    def profile_use(self, b):
        slug = b.get("slug") or ""
        if book.valid_slug(slug):
            book.touch(self._out(), slug)
        return {"ok": True}

    def schedule_share(self, b):
        """Собрать .zip из выбранных расписаний (для друга: откроется и без программы, а в программу добавляется кнопкой «Загрузить из файла»)."""
        out = self._out()
        slug = self.own_group()
        try:
            z, notes = book.export_zip(out, [str(i) for i in (b.get("ids") or [])], slug or "own", sched.group_name(slug) if slug else "", mo.VERSION)
        except book.BookError as e:
            return {"ok": False, "error": str(e)}
        shared = bool(ANDROID and b.get("send") and android.share_file(z))
        return {"ok": True, "path": z.relative_to(out).as_posix(), "name": z.name, "notes": notes, "shared": shared}

    def schedule_import(self, rfile, length, name):
        if length <= 0 or length > book.MAX_UNPACKED:
            return {"ok": False, "error": "файл пустой или слишком большой для расписания"}
        data = rfile.read(length)
        if len(data) != length:
            return {"ok": False, "error": "файл передался не до конца — попробуйте ещё раз"}
        try:
            added = book.import_zip(self._out(), data)
        except book.BookError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "added": added}

    def schedule_groups(self, dept=None, refresh=False):
        """Отделы и группы schedule.sevsu.ru для выпадающего списка; кэш на неделю — работает и офлайн."""
        cache = sched.load_groups_cache()
        fresh = time.time() - cache.get("ts", 0) < 7 * 86400 and not refresh
        err = ""
        try:
            c = mo.MoodleClient(sched.SEVSU_BASE, page_delay=(0.2, 0.5), wait_minutes=1, control=mo.Control(),
                                reporter=self.rep, use_system_proxy=bool(self.settings.get("use_system_proxy")))
            c.no_wait = True
            if not cache.get("departments") or not fresh:
                deps, cur = sched.fetch_departments(c, self.own_group() or sched.DEFAULT_GROUP)   # чья страница — неважно: список отделов на всех один
                if deps:
                    cache.update(departments=deps, current=cur or cache.get("current", ""), ts=time.time())
            dept = dept or cache.get("current") or ""
            if dept and (dept not in cache["groups"] or not fresh or dept != cache.get("current")):
                cache["groups"][dept] = sched.fetch_groups(c, dept)
            sched.save_groups_cache(cache)
        except Exception as e:
            err = mo.describe_error(e)
            dept = dept or cache.get("current") or ""
        return {"ok": bool(cache.get("departments")), "error": err, "offline": bool(err),
                "departments": cache.get("departments", []), "current": dept,
                "groups": cache["groups"].get(dept, []), "selected": self.own_group()}

    # ── Excel-расписание университета ──
    def excel_status(self):
        st = self.settings
        cfg = st.get("schedule_excel") or {}
        out = Path(st.get("out_dir") or self.default_out)
        info = {"mode": cfg.get("mode") if cfg.get("mode") in ("site", "local") else "auto",
                "name": cfg.get("name") or "", "text": (cfg.get("sig") or {}).get("text", ""),
                "ctx": " › ".join((cfg.get("sig") or {}).get("ctx", [])), "on": "excel" in (st.get("schedule_sources") or []),
                "last": None}
        try:
            with mo.fopen(out / sched.SCHEDULE_DIR / "data" / "excel.json", "r", encoding="utf-8") as f:
                d = json.load(f)
            ls = d.get("lessons", [])
            info["last"] = {"updated": d.get("updated", ""), "file": d.get("file", ""), "count": len(ls),
                            "first": ls[0]["date"] if ls else "", "last": ls[-1]["date"] if ls else "",
                            "state": d.get("file_state", ""), "checked": d.get("file_checked", ""),
                            "added": d.get("file_added", 0), "removed": d.get("file_removed", 0),
                            "reason": d.get("file_reason", "")}
        except (OSError, ValueError, KeyError, IndexError):
            pass
        return info

    def _excel_enable(self):
        src = sched.selected_sources(self.settings)
        if "excel" in sched.source_catalog(self.settings) and "excel" not in src:
            src.append("excel")
        self.settings["schedule_sources"] = src

    def excel_links(self):
        """Ссылки на Excel со страницы расписания университета — для выбора файла в окне."""
        page = (self.settings.get("schedule_urls") or {}).get("excel") or sched.SOURCES["excel"]["url"]
        if not sched.is_sevsu_url(page):
            return {"ok": False, "error": "адрес страницы должен быть https на sevsu.ru", "links": [], "page": page}
        try:
            pu = urlparse(page)
            c = mo.MoodleClient(f"{pu.scheme}://{pu.netloc}", page_delay=(0.2, 0.5), wait_minutes=1, control=mo.Control(),
                                reporter=self.rep, use_system_proxy=bool(self.settings.get("use_system_proxy")))
            c.no_wait = True
            r = c.request("GET", page, kind="page")
            if r.status_code >= 400:
                return {"ok": False, "error": f"сайт ответил {r.status_code}", "links": [], "page": page}
            links = sched.find_excel_links(c._text(r), r.url or page)
        except Exception as e:
            return {"ok": False, "error": mo.describe_error(e), "links": [], "page": page}
        group = self.own_group()
        ranked = sched.rank_excel(links, group) if group else links
        top = ranked[0]["score"] if ranked else 0
        for i, l in enumerate(ranked):
            l["best"] = bool(top > 0 and l["score"] == top and i < 3)
        cfg = (self.settings.get("schedule_excel") or {}).get("sig")
        cur = sched.match_sig(links, cfg)
        course, level = sched.excel_course(group) if group else (0, "")
        return {"ok": True, "error": "", "page": page, "links": ranked, "current": cur["url"] if cur else "",
                "hint": f"{course} курс, {level}" if course and level else ""}

    def excel_choose(self, b):
        url = str(b.get("url") or "")
        if not sched.is_sevsu_url(url):
            return {"ok": False, "error": "ссылка должна быть https на sevsu.ru"}
        link = {"url": url, "file": b.get("file") or Path(unquote(urlparse(url).path)).name, "text": str(b.get("text") or ""),
                "col": str(b.get("col") or ""), "ctx": [str(x) for x in (b.get("ctx") or [])][:4]}
        with self.lock:
            self.settings["schedule_excel"] = {"mode": "site", "sig": sched.link_sig(link), "name": link["file"], "url": url}
            self._excel_enable()
            self.save_settings()
        return {"ok": True}

    def excel_auto(self):
        with self.lock:
            self.settings.pop("schedule_excel", None)
            self._excel_enable()
            self.save_settings()
        return {"ok": True}

    def excel_upload(self, rfile, length, name):
        """Файл Excel, выбранный на устройстве (если страницу университета не открыть или она изменилась)."""
        if length <= 0 or length > sched.MAX_XLSX:
            return {"ok": False, "error": "файл пустой или слишком большой для расписания"}
        data = rfile.read(length) if length else b""
        if len(data) != length:
            return {"ok": False, "error": "файл передался не до конца — попробуйте ещё раз"}
        group = self.own_group()
        if not group:
            return {"ok": False, "error": "сначала выберите свою группу — по ней программа найдёт её блок в таблице"}
        try:
            names = xs.list_groups(xs.read_workbook(data))
        except xs.XlsxError as e:
            return {"ok": False, "error": str(e)}
        if not names:
            return {"ok": False, "error": "в таблице не нашёл блоков «Группа : …» — это не расписание занятий"}
        if not any(xs.group_key(n) == xs.group_key(group) for n in names):
            return {"ok": False, "error": f"в файле нет группы «{sched.group_name(group) or group}». В нём: " + ", ".join(names[:12])}
        out = Path(self.settings.get("out_dir") or self.default_out)
        self._write_bin(out / sched.SCHEDULE_DIR / "excel" / sched.LOCAL_XLSX, data)
        with self.lock:
            self.settings["schedule_excel"] = {"mode": "local", "name": mo.safe_filename(name or "") or sched.LOCAL_XLSX}
            self._excel_enable()
            self.save_settings()
        return {"ok": True, "groups": len(names)}

    @staticmethod
    def _write_bin(path: Path, data: bytes):
        mo.fmkdir(path.parent)
        tmp = path.with_name(path.name + ".tmp")
        with mo.fopen(tmp, "wb") as f:
            f.write(data)
        mo.freplace(tmp, path)

    # ── элективы ──
    def _el_creds(self, password=None, username=None):
        if password:
            return ((username or "").strip() or self.settings.get("username") or "", password)
        if self.client and self.client.creds:
            return self.client.creds
        sec = self.vault.load_secret()
        if sec.get("username") and sec.get("password"):
            return (sec["username"], sec["password"])
        return None

    def _sso_cookies(self) -> list:
        """Cookie единого входа СевГУ (auth.sevsu.ru и сайты вуза) — общие для элективов и личного расписания."""
        sec = self.vault.load_secret()
        seen, out = set(), []
        for cs in [sec.get("sso_cookies") or []] + list((sec.get("portals") or {}).values()):
            for c in cs or []:
                k = (c.get("domain"), c.get("name"), c.get("path"))
                if k not in seen:
                    seen.add(k)
                    out.append(c)
        return out

    def _save_sso(self, cookies):
        with self.lock:
            if self.shutdown.is_set() or not cookies or not self.settings.get("remember"):
                return
            try:
                sec = self.vault.load_secret()
                merged = {(c.get("domain"), c.get("name"), c.get("path")): c for c in (sec.get("sso_cookies") or [])}
                for c in cookies:
                    if not (c.get("domain") or "").lstrip(".").endswith(SSO_DOMAIN) or "do.sevsu.ru" in c.get("domain", ""):
                        continue
                    merged[(c.get("domain"), c.get("name"), c.get("path"))] = c
                sec["sso_cookies"] = list(merged.values())[-60:]
                sec.pop("portals", None)
                self.vault.save_secret(sec)
            except Exception:
                pass

    # ── элективы: основной путь — программный интерфейс сайта (iotapi); снимок страницы через браузер — запасной ──
    def _iot(self, password=None, username=None, run=False, control=None):
        """Клиент iot.sevsu.ru. run=True — для действия, которое сейчас выполнится: свой `Control` (его останавливает
        «Отмена» в окне) и быстрый отказ вместо ожидания «оживания» сайта до 15 минут, иначе окно просто крутилось бы."""
        ctl = control or mo.Control()
        if run:
            self.el_ctl = ctl
        e = iotapi.Iot(Path(self.settings.get("out_dir") or self.default_out), self.data_dir, IotReporter(self.rep), ctl,
                       creds=self._el_creds(password, username), cookies=self._sso_cookies(),
                       use_system_proxy=bool(self.settings.get("use_system_proxy")),
                       page_delay=mo.parse_delay(self.settings.get("page_delay"), mo.PAGE_DELAY),
                       file_delay=mo.parse_delay(self.settings.get("file_delay"), mo.FILE_DELAY))
        if run:
            e.c.no_wait = True
            e.c.net_retries = 1                 # один повтор при обрыве, потом «сайт не отвечает» (раньше — две паузы, 5 и 10 с)
            e.c.timeout = (IOT_CONNECT_TIMEOUT, IOT_READ_TIMEOUT)
        tok = getattr(self, "_iot_tok", None)            # ключ доступа живёт только в памяти, пока он действует
        if tok and tok[1] > time.monotonic() and not password:
            e.token, e.token_until = tok
        return e

    def _iot_done(self, e):
        self._keep_portal_cookies(e)
        if e.token:
            self._iot_tok = (e.token, e.token_until)

    def _electives(self, password=None, username=None):
        url = self.settings.get("electives_url") or el.ELECTIVES_URL
        host = mo.urlparse(url).hostname
        return el.Electives(Path(self.settings.get("out_dir") or self.default_out), self.data_dir, self.rep, mo.Control(),
                            url=url, creds=self._el_creds(password, username), cookies=self._sso_cookies(),
                            use_system_proxy=bool(self.settings.get("use_system_proxy")),
                            page_delay=mo.parse_delay(self.settings.get("page_delay"), mo.PAGE_DELAY)), host

    def _keep_portal_cookies(self, e, host=None):
        self._save_sso(e.cookies_out or (e.portal.cookies() if hasattr(e, "portal") else None))

    def electives_state(self):
        d = {"api": self._iot().load() or None}
        snap, _ = self._electives()
        s = snap.load()
        d["snapshot"] = s or None
        d["url"] = self.settings.get("electives_url") or el.ELECTIVES_URL
        d["watch"] = bool(self.settings.get("electives_watch"))
        d["watch_hours"] = int(self.settings.get("electives_watch_hours", 6))
        d["has_creds"] = self._el_creds() is not None
        d["username"] = self.settings.get("username") or ""
        d["dir"] = el.ELECTIVES_DIR
        d["android"] = ANDROID
        d["browser"] = bool(mo.find_browser()) if not d["android"] else False
        return d

    def _iot_fail(self, ex, what="Элективы", sent=False):
        """sent — запрос на запись уже мог дойти до сайта (тогда «не ответил» не значит «не сохранилось»)."""
        if isinstance(ex, mo.Stopped):
            return {"ok": False, "cancelled": True, "sent": sent, "error": "Отменено"}
        need = isinstance(ex, iotapi.IotNeedLogin)
        if isinstance(ex, (mo.NetworkDown, mo.RetriesExhausted)) or isinstance(ex, mo.requests.RequestException):
            msg = "Сайт элективов (iot.sevsu.ru) сейчас не отвечает. " + (
                "Запрос мог дойти до сайта: когда он заработает, нажмите «Обновить» и проверьте, что получилось."
                if sent else "Ничего не изменилось — попробуйте позже.")
            self.rep.log(f"{what}: {msg}", "warn")
            return {"ok": False, "error": msg, "offline": True, "sent": sent, "need_password": False,
                    "debug": str(self.data_dir / "iot_debug.txt")}
        msg = str(ex) if isinstance(ex, iotapi.IotError) else mo.describe_error(ex)
        self.rep.log(f"{what}: {msg}", "warn")
        return {"ok": False, "error": msg, "need_password": need or "вход не удался" in msg,
                "debug": str(self.data_dir / "iot_debug.txt")}

    def electives_cancel(self):
        """«Отмена» в окне: останавливает идущее действие с сайтом элективов (между запросами) и то, что ждёт своей очереди."""
        self.el_gen += 1
        ctl, busy = self.el_ctl, self.el_busy
        if ctl:
            ctl.stop()
        return {"ok": True, "was_busy": bool(busy)}

    def electives_refresh(self, password=None, username=None, *, control=None, notify=True):
        gen = self.el_gen
        with self.el_lock:
            if self.el_gen != gen:
                return self._iot_fail(mo.Stopped())
            e = self._iot(password, username, run=True, control=control) if control else self._iot(password, username, run=True)
            if control is not None:
                e.c.retries = 0      # управляемая синхронизация повторит раздел по своему таймеру
                e.c.net_retries = 0
            self.el_busy = True
            try:
                st = e.refresh()
            except Exception as ex:
                return self._iot_fail(ex)
            finally:
                self.el_busy, self.el_ctl = False, None
            self._iot_done(e)
            self.electives_checked = time.monotonic()
            if notify and st.get("changes"):
                mo.notify(mo.APP_NAME, "Элективы: " + "; ".join(mo.short(c, 70) for c in st["changes"][:3]))
            return {"ok": True, "state": self.electives_state(), "changes": st.get("changes", [])}

    def _iot_action(self, fn_name, args, password=None, what="Элективы", username=None):
        gen = self.el_gen
        with self.el_lock:
            if self.el_gen != gen:                  # пока ждали очереди, нажали «Отмена» — на сайт ничего не отправляем
                return self._iot_fail(mo.Stopped())
            e = self._iot(password, username, run=True)
            self.el_busy = True
            try:
                res = getattr(e, fn_name)(*args)
            except Exception as ex:
                return self._iot_fail(ex, what, sent=e.sending)
            finally:
                self.el_busy, self.el_ctl = False, None
            self._iot_done(e)
            self.electives_checked = time.monotonic()
            return {"ok": True, "message": res.get("message", ""), "state": self.electives_state()}

    def electives_choose(self, block_id, primary, backup, password=None, username=None):
        return self._iot_action("save_choice", (block_id, list(primary or []), list(backup or [])), password, "Выбор электива", username)

    def electives_register(self, event_id, password=None, username=None):
        return self._iot_action("register", (event_id,), password, "Запись на занятие", username)

    def electives_retract(self, reg_id, password=None, username=None):
        return self._iot_action("retract", (reg_id,), password, "Отмена записи на занятие", username)

    # ── запасной путь: снимок страницы через фоновый браузер (Windows) ──
    def electives_snapshot(self, password=None, username=None):
        with self.el_lock:
            e, host = self._electives(password, username)
            try:
                st = e.refresh()
            except Exception as ex:
                return {"ok": False, "error": mo.describe_error(ex),
                        "need_password": "логин и пароль" in str(ex) or "вход не удался" in str(ex),
                        "debug": str(self.data_dir / "electives_debug.txt")}
            self._keep_portal_cookies(e, host)
            return {"ok": True, "state": self.electives_state(), "new": len(st.get("new", []))}

    def electives_act(self, action_id, password=None, username=None):
        with self.el_lock:
            e, host = self._electives(password, username)
            try:
                res = e.act(action_id)
            except Exception as ex:
                return {"ok": False, "error": mo.describe_error(ex)}
            self._keep_portal_cookies(e, host)
            return {"ok": res["ok"], "messages": res["messages"], "state": self.electives_state()}

    # ── «Успеваемость»: электронная ведомость lk.sevsu.ru (lk.py) ──
    # ── старые версии самой программы ──
    def oldver_scan(self) -> dict:
        """Найти скачанные раньше файлы программы (exe, apk, архивы) и остатки обновлений. Сеть не трогает."""
        system = "android" if ANDROID else desktop.system()
        running = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else None
        shared, need = None, False
        if ANDROID:                       # общая память видна только с доступом ко всем файлам (apk) или после termux-setup-storage
            sh = android.shared_storage(Path.home())
            shared, need = (str(sh) if sh else None), sh is None
        dirs = oldver.search_dirs(Path.home(), system, os.path.dirname(running) if running else None, shared)
        busy = []
        with self.lock:
            install_state = self.upd_install["state"]
            installing = install_state in ("downloading", "applying") or (install_state == "ready" and not android.is_apk())
        if running and installing:        # пока идёт обновление, его временные файлы не трогаем
            busy = [updater.new_path(running), updater.part_path(running), running + ".new.part", updater.old_path(running)]
        with self.ov_lock:
            r = oldver.scan(dirs, mo.VERSION, running=running, busy=busy, skip=[self.data_dir, self.lk_out()])
        r.update(ok=True, current=mo.VERSION, system=system, need_access=need, can_ask=android.is_apk(), apk=android.is_apk())
        return r

    def oldver_delete(self, ids) -> dict:
        if not isinstance(ids, list) or not ids:
            return {"ok": False, "error": "ничего не отмечено"}
        found = self.oldver_scan()
        with self.ov_lock:
            res = oldver.delete(found, [str(i) for i in ids[:oldver.MAX_ITEMS]])
        return {"ok": True, **res, "state": self.oldver_scan()}

    def lk_out(self) -> Path:
        return Path(self.settings.get("out_dir") or self.default_out)

    def lk_state(self):
        data = lk.load(self.lk_out())
        d = {"has": bool(data and lk.has_rows(data)), "url": lk.GRADE_URL, "dir": lk.LK_DIR,
             "has_creds": self._el_creds() is not None, "username": self.settings.get("username") or "",
             "debug": str(self.data_dir / "lk_debug.txt")}
        if d["has"]:
            d.update(data=data, summary=lk.summary(data), fetched=data.get("fetched"))
        return d

    def _news_push(self, evs, what):
        """События — в «Что нового» и в уведомления (если вид событий включён). Сбой уведомлений работу не ломает."""
        ncfg = news.normalize(self.settings.get("news"))
        evs = [e for e in evs if ncfg["enabled"] and ncfg["track"].get(e["kind"])]
        if not evs:
            return
        try:
            news.NewsLog(self.lk_out() / mo.NEWS_FILE).add(evs)
            mo.deliver_news(evs, self.settings, self.vault, self.rep)
        except Exception as e:
            self.rep.log(f"{what}: уведомления не отправлены ({mo.describe_error(e)})", "warn")

    def _lk_done(self, changes, imported=False):
        """Новые оценки — в «Что нового» (и в уведомления, если они включены)."""
        self._news_push(lk.news_events(changes), "Успеваемость")
        self.rep.log(f"Успеваемость: {'прочитана сохранённая страница' if imported else 'обновлена с lk.sevsu.ru'}"
                     + (f", новых оценок — {len(changes)}" if changes else ""))
        return {"ok": True, "changes": len(changes), "state": self.lk_state()}

    def lk_refresh(self, password=None, username=None, *, control=None):
        with self.lk_lock:
            try:
                data, cookies, _diag = lk.fetch(self.rep, control or mo.Control(), creds=self._el_creds(password, username),
                                                cookies=self._sso_cookies(),
                                                use_system_proxy=bool(self.settings.get("use_system_proxy")),
                                                page_delay=mo.parse_delay(self.settings.get("page_delay"), mo.PAGE_DELAY))
                self._save_sso(cookies)
                return self._lk_done(lk.save(self.lk_out(), data))
            except Exception as ex:
                msg = str(ex) if isinstance(ex, lk.LkError) else mo.describe_error(ex)
                diag = getattr(ex, "diag", None)
                if diag:       # только адреса и названия форм входа — без паролей и без содержимого страницы
                    try:
                        mo.write_text_atomic(self.data_dir / "lk_debug.txt", "\n".join(diag) + "\n")
                    except OSError:
                        pass
                self.rep.log(f"Успеваемость: {msg}", "warn")
                return {"ok": False, "error": msg, "debug": str(self.data_dir / "lk_debug.txt"),
                        "need_password": "логин и пароль" in msg or "вход не удался" in msg or "страницу входа" in msg}

    def lk_import(self, rfile, length):
        """Страница, сохранённая из браузера: читаем ровно столько, сколько заявлено, и не больше потолка."""
        if length <= 0 or length > lk.MAX_IMPORT:
            return {"ok": False, "error": "файл пустой или слишком большой для страницы успеваемости"}
        raw = rfile.read(length)
        with self.lk_lock:
            try:
                _data, changes = lk.import_html(self.lk_out(), raw)
            except lk.LkError as e:
                return {"ok": False, "error": str(e)}
            return self._lk_done(changes, imported=True)

    def lk_clear(self):
        import shutil
        with self.lk_lock:
            shutil.rmtree(self.lk_out() / lk.LK_DIR, ignore_errors=True)
        return {"ok": True, "state": self.lk_state()}

    # ── задание ──
    def download_queue_info(self):
        with self.lock:
            state = self.job_status()
            armed_courses = []
            if self.armed and self.armed.get("kind") not in ("calendar", "schedule", "transfer"):
                armed_courses = list(self.armed.get("course_ids") or ())
            can_queue = ((state == "idle" and bool(armed_courses)) or
                         (state not in ("idle", "stopping") and self.job_kind in ("full", "sync", "auto")))
            queued = [cid for job in self.download_queue for cid in job["course_ids"]]
            scheduled = list(self.active_course_ids) + armed_courses + queued + sorted(self.completed_course_ids)
            return {"state": state, "armed": bool(self.armed), "can_queue": can_queue,
                    "scheduled_courses": scheduled, "queued_courses": queued, "armed_course_ids": armed_courses}

    def request_download(self, params):
        """Команда из окна: начать сразу либо добавить новые курсы после текущих."""
        with self.lock:
            ids = params.get("course_ids")
            if ids is None:
                ids = self.settings.get("course_ids") or []
            try:
                if not isinstance(ids, list):
                    raise ValueError
                ids = list(dict.fromkeys(int(cid) for cid in ids))
            except (TypeError, ValueError, OverflowError):
                return {"ok": False, "error": "неверный список курсов"}
            if not ids:
                return {"ok": False, "error": "не выбрано ни одного курса"}
            if not self.client and self.offline.get("need_login"):
                return {"ok": False, "error": "Войдите в Moodle, чтобы скачивать материалы.", "need_login": True}
            queue = self.download_queue_info()
            if not queue["can_queue"]:
                return self.start_job({**params, "course_ids": ids})
            already = set(queue["scheduled_courses"])
            fresh = [cid for cid in ids if cid not in already]
            if fresh:
                self.download_queue.append({**params, "course_ids": fresh})
                self.rep.log(f"Добавлено в очередь курсов: {len(fresh)}.")
            return {"ok": True, "queued": True, "added": len(fresh), **self.download_queue_info()}

    def stop_downloads(self, disarm=False):
        with self.lock:
            self.armed = None
            self.download_queue.clear()
            self.completed_course_ids.clear()
            if not disarm and self.control:
                self.control.stop()

    def start_job(self, params):
        with self.lock:
            if self.shutdown.is_set():
                return {"ok": False, "error": "программа закрывается"}
            if self.job_state != "idle":
                return {"ok": False, "error": "загрузка уже идёт"}
            if self.armed and params.get("kind") not in ("schedule", "transfer"):
                return {"ok": False, "error": "загрузка уже ждёт Moodle"}
            moodle_job = params.get("kind") not in ("schedule", "transfer", "auto_sections")
            if params.get("kind") not in ("schedule", "transfer", "calendar", "auto_sections"):
                ids = params.get("course_ids") or self.settings.get("course_ids") or ()
                try:
                    params = {**params, "course_ids": [int(cid) for cid in ids]}
                except (TypeError, ValueError, OverflowError):
                    return {"ok": False, "error": "неверный список курсов"}
            if moodle_job and not self.client:
                if self.offline.get("need_login") or not self.vault.load_secret():
                    return {"ok": False, "error": "Войдите в Moodle, чтобы скачивать материалы.", "need_login": True}
                if self.net["status"] == "down":
                    self.armed = params
                    self.rep.log("Moodle недоступен — загрузка начнётся сама, как только сайт оживёт и я войду.")
                    return {"ok": True, "armed": True}
            if params.get("wait_for_server") and self.net["status"] == "down":
                self.armed = params
                self.rep.log("Сервер недоступен. Загрузка начнётся сама, как только Moodle оживёт.")
                return {"ok": True, "armed": True}
            self.job_state = "running"
            self.job_hint = "running"
            self.job_kind = params.get("kind") or ("sync" if params.get("sync") else "full")
            self.active_course_ids = tuple(params.get("course_ids") or ()) if self.job_kind in ("full", "sync", "auto") else ()
            self.job_started = time.time()
            self.job_finished = None
            self.last_result = None
            self.control = mo.Control(mo.parse_hours(self.settings.get("quiet_hours"))
                                      if self.settings.get("quiet_hours_on") and params.get("kind") != "transfer" else None)
            self.control.reporter = self.rep
            self.rep.reset()
            if android.is_apk() and self.job_kind in ("full", "sync", "auto", "auto_sections"):
                title = "Автообновление" if params.get("auto") or self.job_kind in ("auto", "auto_sections") else "Загрузка материалов"
                done = self.android_download_done = threading.Event()
                android.download_status(title, "0% · 0 Б/с · Подготовка", 0)
                threading.Thread(target=self._android_download_progress, args=(done, title),
                                 name="download-notification", daemon=True).start()
        self.job_thread = threading.Thread(target=self._job, args=(params,), daemon=True)
        self.job_thread.start()
        return {"ok": True}

    def _job(self, params):
        if params.get("kind") == "auto_sections":
            return self._auto_sections_job(params)
        if params.get("kind") == "schedule":
            return self._schedule_job(params)
        if params.get("kind") == "transfer":
            return self._transfer_job(params)
        if params.get("kind") == "calendar":
            return self._calendar_job(params)
        t0 = time.monotonic()
        res = None
        auto = bool(params.get("auto"))
        managed = bool(params.get("managed"))
        try:
            if not self.client:
                self.try_saved_login()
            if not self.client:
                if self.login_state == "offline" and not self.offline.get("need_login"):
                    raise mo.NetworkDown("Moodle недоступен")
                raise mo.LoginError("нужно войти в Moodle")
            client = self.client
            client.control = self.control
            client.rep = self.rep
            ids = [int(x) for x in params.get("course_ids", ())]
            known = {c.id: c for c in self.courses}
            selected = [mo.Course(**{k: v for k, v in known[i].to_dict().items()}) for i in ids if i in known]
            if not selected:
                raise mo.MoodleError("не выбрано ни одного курса")
            st = self.settings
            opts = mo.JobOptions(out_dir=Path(st.get("out_dir") or self.default_out), mode=int(st.get("mode", 1)),
                                 sync=bool(params.get("sync")), pdf=bool(st.get("pdf")), zip=bool(st.get("zip")),
                                 original_names=bool(st.get("original_names")), index_in_mode2=bool(st.get("index_in_mode2")),
                                 keep_versions=bool(st.get("keep_versions", True)), rules=st.get("rules"), dir_template=st.get("layout_dir") or "",
                                 file_template=st.get("layout_file") or "", news=st.get("news"),
                                 calendar=st.get("calendar"), calendar_on=not managed and deadlines.normalize(st.get("calendar"))["auto"],
                                 schedule_group=self.own_group(),
                                 grades_on=bool(st.get("save_grades", True)) and (not managed or params.get("grades", False)))
            self.rep.log(f"{'Автообновление' if auto else 'Быстрая синхронизация' if opts.sync else 'Загрузка'}: курсов {len(selected)}, "
                         f"режим {opts.mode}, папка {opts.out_dir}")
            if auto:     # сначала сверяем диск: недостающее помечается к докачке, готовое пропускается
                mo.prepare_auto_update(opts.out_dir, [c.id for c in selected], opts.mode, self.rep)
            if auto and not params.get("zip", True):
                opts.skip_zip = True
            res = mo.run_job(client, selected, opts, self.rep, self.control)
            if res.aborted == "session":
                self.course_login_required()
            took = mo.fmt_dur(time.monotonic() - t0)
            head = {"network": "Прервано: нет связи", "session": "Прервано: сессия истекла",
                    "stopped": "Остановлено"}.get(res.aborted, "Готово")
            text = f"{'Автообновление. ' if auto else ''}{head} за {took}. {mo.summary_text(res, opts)}"
            if auto and not managed:
                watch.record_result(self.data_dir, res.aborted is None, text, time.time())
            self.last_result = {"ok": res.aborted is None, "text": text, "aborted": res.aborted,
                                "failures": len(res.failures), "new": len(res.new_files), "news": len(res.events)}
            self.rep.log(text)
            try:
                sent = mo.deliver_news(res.events, st, self.vault, self.rep) if res.events else {}
            except Exception as e:   # уведомления не должны ломать итог загрузки
                sent = {}
                self.rep.log(f"Уведомления о новом не отправлены: {mo.describe_error(e)}", "warn")
            if not managed and not getattr(self, "android_download_done", None) and res.aborted != "stopped" and not (sent.get("toast") and res.aborted is None):
                mo.notify(mo.APP_NAME, text, ok=res.aborted is None)
            if not managed and res.aborted != "stopped" and search.normalize(st.get("search"))["auto"]:
                self.search_start()   # индекс поиска обновляется в фоне; загрузку это не задерживает
        except (mo.LoginError, mo.SessionExpired):
            self.course_login_required()
            msg = "Сессия Moodle истекла. Войдите снова и повторите загрузку."
            self.last_result = {"ok": False, "text": msg, "aborted": "session"}
            self.rep.log(msg, "warn")
            if auto and not managed:
                watch.record_result(self.data_dir, False, msg, time.time())
        except Exception as e:
            msg = mo.describe_error(e)
            self.last_result = {"ok": False, "text": f"Ошибка: {msg}", "aborted": "error"}
            self.rep.log(f"Ошибка: {msg}", "error")
            if not managed and not getattr(self, "android_download_done", None):
                mo.notify(mo.APP_NAME, f"Ошибка: {msg}", ok=False)
            if auto and not managed:
                watch.record_result(self.data_dir, False, f"Автообновление не вышло: {msg}", time.time())
        finally:
            self._cal_badge_at = -99.0     # сроки могли измениться — значок пересчитать сразу
            if self.client:
                self.client.control = self.idle_control
            if not managed:
                self._finish_course_job(bool(res is not None and self.last_result and self.last_result.get("ok")))

    def _android_download_progress(self, done: threading.Event, title: str):
        highest = 0
        last_reported_delay = None
        while not done.wait(2):
            with self.lock:
                if self.android_download_done is not done:
                    return
                overall = self.rep.overall() or {}
                index, total = self.auto_download_progress
                percent = overall.get("pct", 0)
                if total:
                    fraction = percent if self.job_kind == "auto" else 0
                    percent = (index * 100 + fraction) / total
                highest = max(highest, min(99, int(percent)))
                state = self.job_status()
                status = {"paused": "Пауза", "waiting_network": "Ожидаю сеть",
                          "waiting_window": "Тихие часы", "stopping": "Останавливаю…"}.get(state)
                speed = overall.get("speed", 0) if not status and (not total or self.job_kind == "auto") else 0
                file = self.rep.file
                archive = file and file["title"] == mo.ARCHIVE_STEP
                delay = None
                if archive:
                    speed = 0
                elif not speed and state in ("running", "waiting_network"):
                    delay = android.download_restriction()
                    if not delay and file and (file["total"] is not None or not file["quiet"]):
                        if time.monotonic() - file["_last_rx"] >= 20:
                            delay = "Жду данные от Moodle"
                if delay and delay != last_reported_delay:
                    self.rep.log(f"Фоновая загрузка: {delay}.")
                last_reported_delay = delay
                detail = f"{highest}% · {mo.hsize(speed)}/с"
                label = delay or status or (mo.ARCHIVE_STEP if archive else
                                            self.auto_section if speed else "Обрабатываю материалы")
                if label:
                    detail += f" · {label}"
                android.download_status(title, detail, highest)

    def _mark_job_idle(self):
        if getattr(self, "android_download_done", None):
            self.android_download_done.set()
            self.android_download_done = None
            android.download_status("", "", 0)
            result = self.last_result or {}
            if result.get("aborted") == "stopped" or (self.control and self.control.stopped):
                title = "Загрузка остановлена"
            elif result.get("aborted") == "session":
                title = "Требуется вход в Moodle"
            elif result.get("partial") or result.get("failures"):
                title = "Загрузка завершена с ошибками"
            elif result.get("ok"):
                title = "Загрузка завершена"
            else:
                title = "Не удалось завершить загрузку"
            detail = result.get("text") or "Подробности в журнале загрузок."
            android.notify(title, f"100% · {detail}" if title == "Загрузка завершена" else detail)
        self.job_finished = time.time()
        self.control = None
        self.job_state = "idle"

    def _finish_course_job(self, completed):
        with self.lock:
            completed = completed and self.control and not self.control.stopped
            self._mark_job_idle()
            if completed and self.download_queue:
                self.completed_course_ids.update(self.active_course_ids)
            self.active_course_ids = ()
            if self.download_queue and (not completed or not self.start_job(self.download_queue.popleft())["ok"]):
                self.download_queue.clear()
                self.rep.log("Очередь загрузки отменена. Выберите нужные курсы, чтобы запустить их снова.", "warn")
            if self.job_state == "idle" and not self.armed:
                self.completed_course_ids.clear()

    def _schedule_job(self, params):
        t0 = time.monotonic()
        self.rep.schedule_progress("Подготовка расписания", "Подключаю источники")
        st = self.settings
        if params.get("profile"):
            return self._schedule_job_other(params, t0)
        personal_creds = params.pop("personal_creds", None)
        try:
            source_settings = st
            if personal_creds:
                # Для ручного входа используем официальный адрес и отдельную сессию.
                source_settings = {**st, "schedule_urls": {**(st.get("schedule_urls") or {}),
                                                            "timetable": sched.SOURCES["timetable"]["url"]}}
            job = sched.ScheduleJob(Path(st.get("out_dir") or self.default_out), self.own_group(),
                                    ["timetable"] if personal_creds else sched.selected_sources(st), self.rep, self.control,
                                    source_settings=source_settings, pdf=bool(st.get("schedule_pdf", True)),
                                    use_system_proxy=bool(st.get("use_system_proxy")),
                                    page_delay=mo.parse_delay(st.get("page_delay"), mo.PAGE_DELAY),
                                    creds=personal_creds or self._el_creds(), cookies=[] if personal_creds else self._sso_cookies(),
                                    excel=st.get("schedule_excel"),
                                    progress=self.rep.schedule_progress)
            try:
                res = job.run(params.get("range", "2weeks"), params.get("from"), params.get("to"))
            finally:
                if not personal_creds:
                    self._save_sso(job.cookies_out)
                if job.excel_out:                   # файл нашли сами — запоминаем, чтобы в следующий раз не перебирать
                    with self.lock:
                        self.settings["schedule_excel"] = job.excel_out
                        self.save_settings()
            if job.errors and (res["total"] == 0 or all(n is None for n in res["per_source"].values())):
                raise mo.MoodleError("; ".join(dict.fromkeys(job.errors.values())))
            title = "Личное расписание" if personal_creds else "Расписание"
            count = res["per_source"].get("timetable", 0) if personal_creds else res["total"]
            text = (f"{title} сохранено за {mo.fmt_dur(time.monotonic() - t0)}: {count} пар "
                    f"({res['range'][0]} — {res['range'][1]})")
            if res.get("per_source", {}).get("excel"):
                text += f". Из Excel-таблицы взят весь семестр ({res['per_source']['excel']} пар)"
                xr = job.excel_report or {}
                if xr.get("state") == "updated":
                    text += f"; файл на сайте обновили (пар +{xr.get('added', 0)}, −{xr.get('removed', 0)})"
                    if xr.get("added") or xr.get("removed"):
                        self._news_push([news.make_event("schedule_file", 0, "Расписание", "Excel-таблица расписания обновлена",
                                                         detail=f"добавилось пар: {xr.get('added', 0)}, убралось: {xr.get('removed', 0)}",
                                                         section=xr.get("name", ""), key=xr.get("sha") or xr.get("name", ""))], "Расписание")
                elif xr.get("state") == "stale":
                    text += f"; сайт недоступен — расписание по сохранённому файлу от {xr.get('saved', '?')}"
            if res.get("note"):
                text += ". " + res["note"]
            self.last_result = {"ok": True, "text": text, "aborted": None, "kind": "schedule"}
            self.rep.log(text)
            if not params.get("managed"):
                mo.notify(mo.APP_NAME, text)
        except (mo.Stopped, KeyboardInterrupt):
            saved = (self.rep.schedule_step or {}).get("revision", 0)
            text = ("Обновление расписания остановлено. Уже загруженные данные сохранены" if saved
                    else "Сохранение расписания остановлено")
            self.last_result = {"ok": bool(saved), "text": text, "aborted": "stopped", "kind": "schedule"}
        except Exception as e:
            self.last_result = {"ok": False, "text": f"Расписание: {mo.describe_error(e)}", "aborted": "error", "kind": "schedule"}
            self.rep.log(self.last_result["text"], "error")
        finally:
            if params.get("managed"):
                self.rep.schedule_step = None
            if not params.get("managed"):
                with self.lock:
                    self._mark_job_idle()


    def _schedule_job_other(self, params, t0):
        """Расписание чужой группы: официальный сайт и (по желанию) Excel университета. Личные источники не используются,
        свои данные не трогаются — всё в Расписание/Другие группы/<код>/."""
        st, out, slug = self.settings, self._out(), params["profile"]
        root = book.profile_dir(out, slug)
        fresh = not (root / "schedule.json").exists()        # группу только что добавили: если не скачается, пустую запись не оставляем
        try:
            pr = book.read_profile(root)
            sources = [x for x in (params.get("sources") or pr.get("sources") or ["schedule"]) if x in ("schedule", "excel")] or ["schedule"]
            job = sched.ScheduleJob(out, slug, sources, self.rep, self.control, urls=st.get("schedule_urls"), pdf=False,
                                    use_system_proxy=bool(st.get("use_system_proxy")),
                                    page_delay=mo.parse_delay(st.get("page_delay"), mo.PAGE_DELAY), excel=pr.get("excel"), profile=slug,
                                    progress=self.rep.schedule_progress)
            try:
                res = job.run(params.get("range", "semester"), params.get("from"), params.get("to"))
            finally:
                if job.excel_out:
                    book.write_profile(root, excel=job.excel_out)
            title = book.pick_title(job.site_info.get("group_name") or "", slug, pr.get("title") or "")
            book.write_profile(root, title=title, sources=sources, last_used=int(time.time()), refreshed=int(time.time()))
            if res["total"] == 0 or all(n is None for n in res["per_source"].values()):
                why = "; ".join(dict.fromkeys(job.errors.values()))
                text = (f"Расписание группы «{title}»: {why}" if why else
                        f"Расписание группы «{title}»: пар не нашлось. Проверьте код группы и период; сайт мог ещё не выложить расписание.")
                if fresh:
                    book.delete_profile(out, slug)
                    text += ". Группа не добавлена в список."
                self.last_result = {"ok": False, "text": text, "aborted": "error", "kind": "schedule"}
            else:
                text = f"Расписание группы «{title}» сохранено за {mo.fmt_dur(time.monotonic() - t0)}: {res['total']} пар"
                if res.get("note"):
                    text += ". " + res["note"]
                self.last_result = {"ok": True, "text": text, "aborted": None, "kind": "schedule"}
            self.rep.log(text)
        except (mo.Stopped, KeyboardInterrupt):
            self.last_result = {"ok": False, "text": "Сохранение расписания остановлено", "aborted": "stopped", "kind": "schedule"}
        except Exception as e:
            self.last_result = {"ok": False, "text": f"Расписание группы: {mo.describe_error(e)}", "aborted": "error", "kind": "schedule"}
            self.rep.log(self.last_result["text"], "error")
            if fresh and not (root / "schedule.json").exists():
                book.delete_profile(out, slug)
        finally:
            with self.lock:
                self._mark_job_idle()

    # ── перенос данных на другое устройство (архив / Wi-Fi) ──
    def _tr_roots(self):
        return Path(self.settings.get("out_dir") or self.default_out), self.data_dir

    def _tr_sender_info(self):
        sd = self.tr_sender
        if sd and not sd.active:
            sd.stop()
            self.tr_sender = sd = None
        if not sd:
            return None
        info = sd.info(self.tr_ip)
        info["qr"] = qr.to_svg(qr.make(info["url"]))
        return info

    def transfer_state(self, include_inventory=True):
        inv = transfer.inventory(*self._tr_roots()) if include_inventory else None
        busy = self.job_state != "idle" and self.job_kind == "transfer"
        prog = None
        if busy:
            f = self.rep.snapshot(self.rep.seq)["file"]
            prog = {"title": f["title"], "done": f["done"], "total": f["total"], "speed": f["speed"]} if f else {}
        return {"busy": busy, "prog": prog, "cats": [{"id": i, "title": t, "hint": h, "default": i in transfer.DEFAULT_CATS, **inv.get(i, {"files": 0, "bytes": 0, "stamp": 0})}
                         for i, t, h in transfer.CATS] if inv is not None else None,
                "sender": self._tr_sender_info(), "last": self.tr_last, "android": ANDROID, "apk": android.is_apk(),
                "dir": "Перенос"}

    def transfer_serve(self, cats, ip=None):
        out, data = self._tr_roots()
        cats = [c for c in cats if c in transfer.CAT_IDS]
        if not cats:
            return {"ok": False, "error": "отметьте, что передавать"}
        if self.tr_sender:
            self.tr_sender.stop()
        self.tr_ip = ip or None
        self.tr_sender = transfer.Sender(out, data, cats, self.settings, self.rep)
        try:
            self.tr_sender.start()
        except OSError as e:
            self.tr_sender = None
            return {"ok": False, "error": f"не удалось открыть порт: {mo.describe_error(e)}"}
        self.rep.log("Передача по Wi-Fi включена. Раздача закроется через 15 минут без передачи файлов.")
        return {"ok": True, "state": self.transfer_state(include_inventory=False)}

    def transfer_address(self, ip):
        sender = self.tr_sender
        if not sender or not sender.active:
            return {"ok": False, "error": "передача остановлена. Запустите её снова."}
        self.tr_ip = sender.info(ip)["ip"]
        return {"ok": True, "state": self.transfer_state(include_inventory=False)}

    def transfer_preview(self, address, cats, force):
        """Сводка файлов для приёма по Wi-Fi. Подтверждение заново сверяет данные перед записью."""
        cats = [c for c in transfer.CAT_IDS if c in (cats or [])]
        if not cats:
            return {"ok": False, "error": "отметьте, что принять"}
        try:
            base, _ = transfer.parse_address(address)
            manifest = transfer.fetch_manifest(base)
            out, data = self._tr_roots()
            plan = transfer.make_plan(manifest, cats, out, data, bool(force))
            transfer.check_space(plan, out, data)
        except transfer.TransferError as e:
            return {"ok": False, "error": mo.scrub_log(e)}
        return {"ok": True, "device": str(manifest.get("device") or "")[:120], "files": len(plan["items"]),
                "bytes": plan["bytes"], "settings": bool(plan["settings"]), "kept": len(plan["notes"]),
                "categories": [title for key, title, _ in transfer.CATS
                               if key in cats and key in (manifest.get("cats") or {})]}

    def transfer_stop(self):
        if self.tr_sender:
            self.tr_sender.stop()
            self.tr_sender = None
            self.rep.log("Передача по Wi-Fi остановлена.")
        return {"ok": True}

    def transfer_share_archive(self):
        last = self.tr_last or {}
        if not ANDROID or not last.get("ok") or last.get("kind") != "export":
            return {"ok": False, "error": "сначала соберите ZIP-архив"}
        out, _ = self._tr_roots()
        archive = out / last["path"]
        if not archive.is_file():
            return {"ok": False, "error": "архив перемещён или удалён"}
        if not android.share_file(archive):
            return {"ok": False, "error": "не удалось открыть меню отправки. Архив можно найти через «Показать архив»."}
        return {"ok": True}

    def _transfer_job(self, params):
        t0 = time.monotonic()
        out, data = self._tr_roots()
        action = params.get("action")
        cats = [c for c in params.get("cats") or [] if c in transfer.CAT_IDS]
        file = params.get("file")
        try:
            if action == "export":
                dest = out / "Перенос" / f"MoodleOffline-перенос-{datetime.now():%Y-%m-%d_%H%M}.zip"
                res = transfer.export_archive(dest, out, data, cats, self.settings, self.rep, self.control)
                text = (f"Архив готов за {mo.fmt_dur(time.monotonic() - t0)}: {res['files']} файлов, "
                        f"{transfer._fmt_size(res['size'])}. Лежит в папке «Перенос» в папке сохранения.")
                if res["skipped"]:
                    text += f" Не вошло: {len(res['skipped'])} (файлы заняты или исчезли)."
                self.tr_last = {"ok": True, "kind": "export", "text": text, "path": f"Перенос/{dest.name}"}
            else:
                if action == "pull":
                    base, _code = transfer.parse_address(params.get("address") or "")
                    res = transfer.pull(base, cats, out, data, self.rep, self.control, bool(params.get("force")))
                else:
                    res = transfer.import_archive(Path(file), cats, out, data, self.rep, self.control, bool(params.get("force")))
                text = self._tr_finish(res, cats, time.monotonic() - t0)
                self.tr_last = {"ok": res["failed"] == 0, "kind": action, "text": text, "notes": res["notes"], "errors": res["errors"]}
            self.last_result = {"ok": self.tr_last["ok"], "text": self.tr_last["text"], "aborted": None, "kind": "transfer"}
            self.rep.log(self.tr_last["text"])
            mo.notify(mo.APP_NAME, self.tr_last["text"], ok=self.tr_last["ok"])
        except (mo.Stopped, KeyboardInterrupt):
            self.tr_last = {"ok": False, "kind": action, "text": "Перенос остановлен. Скопированное сохранено, остальное — при повторе."}
            self.last_result = {"ok": False, "text": self.tr_last["text"], "aborted": "stopped", "kind": "transfer"}
        except Exception as e:
            self.tr_last = {"ok": False, "kind": action, "text": f"Перенос: {mo.describe_error(e)}"}
            self.last_result = {"ok": False, "text": self.tr_last["text"], "aborted": "error", "kind": "transfer"}
            self.rep.log(self.tr_last["text"], "error")
        finally:
            if file:
                mo.funlink(file)
            with self.lock:
                self._mark_job_idle()

    def _tr_finish(self, res, cats, took):
        """Применяет настройки и обновляет то, что программа держит в памяти; возвращает текст итога."""
        changed = []
        if res.get("settings"):
            changed = transfer.apply_settings(res["settings"], self.settings)
            if changed:
                self.save_settings()
        if "courses" in cats and self.login_state in ("idle", "offline", "error") and not self.client:
            self.login_state = "idle"
            self.go_offline("данные с другого устройства")
        self._news = self._cal = None      # лента и сроки могли обновиться — перечитать
        adopted = self.adopt_courses(force=True) if "materials" in cats else []   # файлы курсов пришли — запишем курсы в память
        parts = [f"Перенос готов за {mo.fmt_dur(took)}: получено файлов {res['copied']} из {res['total']} ({transfer._fmt_size(res['bytes'])})"]
        if changed:
            parts.append(f"настроек применено: {len(changed)}")
        if res["failed"]:
            parts.append(f"не получилось: {res['failed']}")
        if adopted:
            parts.append(f"курсов появилось в разделе «Курсы» как скачанные: {len(adopted)}")
        if not res["total"] and not changed:
            parts = ["Всё уже на месте — ничего нового нет"]
            if adopted:
                parts.append(f"курсов появилось в разделе «Курсы» как скачанные: {len(adopted)}")
        if res["from"]:
            parts.append(f"данные с устройства «{res['from']}»")
        return ", ".join(parts) + "."

    def transfer_upload(self, rfile, length, cats, force):
        """Принимает ZIP потоком. Каждый запрос владеет своим временным файлом до передачи задачи."""
        if self.job_state != "idle":
            return {"ok": False, "error": "сейчас идёт другая задача"}
        if length <= 0 or not any(c in transfer.CAT_IDS for c in cats):
            return {"ok": False, "error": "выберите архив и отметьте, что принять"}
        mo.fmkdir(self.data_dir)
        fd, path = tempfile.mkstemp(prefix="incoming-transfer-", suffix=".zip", dir=self.data_dir)
        job_owns_file = False
        try:
            left = length
            with os.fdopen(fd, "wb") as target:
                while left:
                    chunk = rfile.read(min(1 << 20, left))
                    if not chunk:
                        return {"ok": False, "error": "файл передался не до конца — попробуйте ещё раз"}
                    target.write(chunk)
                    left -= len(chunk)
            man = transfer.read_archive_manifest(Path(path))
            result = self.start_job({"kind": "transfer", "action": "import", "cats": cats, "file": path, "force": force})
            job_owns_file = result.get("ok", False)
            return {**result, "summary": man.get("cats", {}), "device": man.get("device", ""),
                    "created": man.get("created", "")}
        except (transfer.TransferError, OSError) as exc:
            return {"ok": False, "error": mo.describe_error(exc)}
        finally:
            if not job_owns_file:
                mo.funlink(path)

    # ── поиск по материалам ──
    def search_index(self) -> search.Index:
        path = Path(self.settings.get("out_dir") or self.default_out)
        with self.lock:
            if not self._search or self._search[0] != path:
                self._search = (path, search.Index(path))
            return self._search[1]

    def search_query(self, q):
        try:
            limit = int(q.get("limit") or 30)
        except ValueError:
            limit = 30
        groups = [g for g in (q.get("groups") or "").split(",") if g]
        return self.search_index().search(q.get("q", ""), course=q.get("course") or None, groups=groups,
                                          limit=min(100, max(1, limit)), order="new" if q.get("order") == "new" else "rank")

    def search_info(self):
        return {"status": self.search_index().status(), "cfg": search.normalize(self.settings.get("search")),
                "groups": search.groups_meta(), "progress": dict(self.search_prog), "last": self.search_last}

    def search_progress(self):
        return {**self.search_prog, "last": self.search_last}

    def search_start(self, full=False):
        with self.lock:
            if self.search_thread and self.search_thread.is_alive():
                return {"ok": False, "error": "индексация уже идёт"}
            out = Path(self.settings.get("out_dir") or self.default_out)
            if not out.is_dir():
                return {"ok": False, "error": "папка с материалами не найдена — сначала скачайте что-нибудь"}
            self.search_ev.clear()
            self.search_prog = {"running": True, "phase": "scan", "done": 0, "total": 0, "current": ""}
            self.search_thread = threading.Thread(target=self._search_job, args=(out, bool(full)), daemon=True)
            self.search_thread.start()
        return {"ok": True}

    def _search_job(self, out, full):
        def prog(d):
            self.search_prog = {**d, "running": True}
        try:
            r = mo.search_pass(out, self.settings, self.rep, full=full, stop=self.search_ev, progress=prog)
            self.search_last = ({**r, "indexed": r.get("ok", 0), "ok": not r.get("stopped"), "text": mo.search_summary(r)} if r
                                else {"ok": False, "text": "Индекс не обновлён — подробности в журнале"})
        except Exception as e:  # noqa: BLE001
            self.search_last = {"ok": False, "text": f"Индекс не обновлён: {mo.describe_error(e)}"}
        finally:
            self.search_prog = {"running": False, "phase": "done", "done": 0, "total": 0, "current": ""}

    def search_settings_save(self, b):
        cfg = search.normalize(b.get("cfg"))
        with self.lock:
            self.settings["search"] = cfg
            self.save_settings()
        return {"ok": True, "cfg": cfg}

    # ── заметки ──
    def notes_out(self) -> Path:
        return Path(self.settings.get("out_dir") or self.default_out)

    def notes_trash(self) -> Path:
        return self.data_dir / "notes_trash"

    def notes_list(self, q) -> dict:
        try:
            course = int(q["course"]) if q.get("course") not in (None, "") else None
        except ValueError:
            course = None
        item = q.get("item") or None
        lst = notes.list_notes(self.notes_out(), course=course, item=item if course is not None else None,
                               general=q.get("general") == "1", q=q.get("q", ""))
        return {"notes": lst[:500], "total": len(lst), "dir": notes.NOTES_DIR}

    def notes_get(self, q) -> dict:
        try:
            return {"ok": True, "note": notes.get_note(self.notes_out(), q.get("id", ""))}
        except notes.NoteError as e:
            return {"ok": False, "error": str(e)}

    def notes_attach(self, rfile, length, nid, name) -> dict:
        """Прикрепить файл к заметке: тело запроса — сам файл (читается кусками, в память целиком не попадает)."""
        try:
            f = notes.add_attachment(self.notes_out(), str(nid or ""), str(name or ""), rfile.read, int(length or 0))
            files = notes.list_attachments(self.notes_out(), str(nid or ""))
        except notes.NoteError as e:
            return {"ok": False, "error": str(e)}
        except OSError as e:
            return {"ok": False, "error": "не удалось записать файл: " + mo.describe_error(e)}
        self.notes_changed()
        return {"ok": True, "file": f, "files": files}

    def notes_detach(self, b) -> dict:
        try:
            files = notes.delete_attachment(self.notes_out(), str(b.get("id") or ""), str(b.get("name") or ""))
        except notes.NoteError as e:
            return {"ok": False, "error": str(e)}
        except OSError as e:
            return {"ok": False, "error": "не удалось убрать файл: " + mo.describe_error(e)}
        self.notes_changed()
        return {"ok": True, "files": files}

    def notes_save(self, b) -> dict:
        try:
            try:
                course = int(b["course"]) if b.get("course") not in (None, "") else None
            except (TypeError, ValueError):
                course = None
            n = notes.save_note(self.notes_out(), nid=b.get("id") or None, title=str(b.get("title") or ""),
                                body=str(b.get("body") or ""), course=course, course_name=str(b.get("course_name") or ""),
                                item=str(b.get("item") or "") or None, item_name=str(b.get("item_name") or ""),
                                pinned=b.get("pinned") if isinstance(b.get("pinned"), bool) else None)
        except notes.NoteError as e:
            return {"ok": False, "error": str(e)}
        except OSError as e:
            return {"ok": False, "error": "не удалось записать заметку: " + mo.describe_error(e)}
        self.notes_changed()
        return {"ok": True, "note": n}

    def notes_delete(self, b) -> dict:
        try:
            r = notes.delete_note(self.notes_out(), str(b.get("id") or ""), self.notes_trash())
        except notes.NoteError as e:
            return {"ok": False, "error": str(e)}
        except OSError as e:
            return {"ok": False, "error": "не удалось удалить заметку: " + mo.describe_error(e)}
        self.notes_changed()
        return {"ok": True, **r}

    def notes_restore(self, b) -> dict:
        try:
            n = notes.restore_note(self.notes_out(), str(b.get("trash") or ""), self.notes_trash())
        except notes.NoteError as e:
            return {"ok": False, "error": str(e)}
        except OSError as e:
            return {"ok": False, "error": "не удалось вернуть заметку: " + mo.describe_error(e)}
        self.notes_changed()
        return {"ok": True, "note": n}

    def notes_pin(self, b) -> dict:
        try:
            n = notes.set_pinned(self.notes_out(), str(b.get("id") or ""), bool(b.get("pinned")))
        except notes.NoteError as e:
            return {"ok": False, "error": str(e)}
        except OSError as e:
            return {"ok": False, "error": "не удалось записать заметку: " + mo.describe_error(e)}
        self.notes_changed()
        return {"ok": True, "note": n}

    def notes_delete_many(self, b) -> dict:
        ids = b.get("ids")
        if not isinstance(ids, list) or not ids:
            return {"ok": False, "error": "Не выбрано ни одной заметки."}
        try:
            r = notes.delete_many(self.notes_out(), [str(i) for i in ids[:2000]], self.notes_trash())
        except OSError as e:
            return {"ok": False, "error": "не удалось удалить заметки: " + mo.describe_error(e)}
        self.notes_changed()
        return {"ok": True, **r}

    def notes_restore_many(self, b) -> dict:
        names = b.get("trash")
        if not isinstance(names, list) or not names:
            return {"ok": False, "error": "Нечего возвращать."}
        try:
            r = notes.restore_many(self.notes_out(), [str(i) for i in names[:2000]], self.notes_trash())
        except OSError as e:
            return {"ok": False, "error": "не удалось вернуть заметки: " + mo.describe_error(e)}
        self.notes_changed()
        return {"ok": True, **r}

    def notes_changed(self):
        """После правки заметки обновляем индекс поиска — но только если им уже пользовались, и не чаще раза в несколько
        секунд (пока человек печатает, заметка сохраняется часто)."""
        try:
            if not self.search_index().status().get("exists"):
                return
        except Exception:  # noqa: BLE001
            return
        with self.lock:
            if getattr(self, "_notes_timer", None):
                self._notes_timer.cancel()
            t = threading.Timer(4.0, self.search_start)
            t.daemon = True
            self._notes_timer = t
            t.start()

    # ── нейросеть ──
    # ── доступ для внешних нейросетей (mcp_server.py) ──
    def mcp_cfg(self) -> dict:
        return mcp_server.normalize(self.settings.get("mcp"))

    def mcp_token(self) -> str:
        t = self.vault.load_mcp().get("token")
        return t if isinstance(t, str) else ""

    def mcp_apply(self, wait: float = 0.0):
        """Приводит сервер в соответствие с настройками: включён — слушает 127.0.0.1:порт, выключен — закрыт.
        wait — сколько секунд ждать, пока освободится порт (при перезапуске программы прежняя копия ещё уходит)."""
        with self._mcp_busy:
            self._mcp_apply(wait)

    def _mcp_apply(self, wait: float):
        with self.lock:
            if self.shutdown.is_set():
                return
            cfg = self.mcp_cfg()
            if self.mcp and (not cfg["enabled"] or self.mcp.port != cfg["port"]):
                self.mcp.stop()
                self.mcp = None
            if not cfg["enabled"]:
                self.mcp_error = ""
                return
            if self.mcp and self.mcp.running:
                return
            if not self.mcp_token():                          # без токена сервер не открываем
                self.mcp_error = "Нет токена — создайте его в окне."
                return
        end = time.monotonic() + max(0.0, wait)
        while True:
            if self.shutdown.is_set():
                return
            srv = mcp_server.McpServer(cfg["port"], self.mcp_tools, self.mcp_token, self.mcp_log, mo.VERSION)
            try:
                srv.start()
            except OSError as e:
                if time.monotonic() < end:
                    time.sleep(1.0)
                    continue
                with self.lock:
                    self.mcp_error = f"Порт {cfg['port']} занят или недоступен ({getattr(e, 'strerror', '') or e}). Выберите другой порт."
                return
            with self.lock:
                if self.shutdown.is_set():
                    srv.stop()
                    return
                self.mcp, self.mcp_error = srv, ""
            return

    def mcp_stdio(self) -> dict | None:
        """Как клиенту запустить stdio-вариант: только из исходников и Termux (у .exe нет консоли, у .apk нет python)."""
        if getattr(sys, "frozen", False) or android.is_apk():
            return None
        return {"command": sys.executable or "python", "args": [str(Path(mo.__file__).resolve()), "--mcp"]}

    def mcp_info(self) -> dict:
        cfg, tok = self.mcp_cfg(), self.mcp_token()
        return {"cfg": cfg, "running": bool(self.mcp and self.mcp.running), "error": self.mcp_error,
                "url": f"http://127.0.0.1:{cfg['port']}/mcp", "has_token": bool(tok), "token_mask": mcp_server.mask(tok),
                "log": self.mcp_log.tail(30), "total": self.mcp_log.total, "stdio": self.mcp_stdio(),
                "tools": {"materials": [n for n, t in mcp_server.TOOLS.items() if t[0] == "materials"],
                          "notes": [n for n, t in mcp_server.TOOLS.items() if t[0] == "notes"]}}

    def mcp_settings_save(self, b) -> dict:
        cur = self.mcp_cfg()
        port = b.get("port", cur["port"])
        try:
            port_n = int(port)
        except (TypeError, ValueError):
            port_n = 0
        if not (mcp_server.MIN_PORT <= port_n <= mcp_server.MAX_PORT):
            return {"ok": False, "error": f"Порт — число от {mcp_server.MIN_PORT} до {mcp_server.MAX_PORT}."}
        cfg = mcp_server.normalize({"enabled": b.get("enabled", cur["enabled"]), "port": port_n,
                                    "materials": b.get("materials", cur["materials"]), "notes": b.get("notes", cur["notes"])})
        with self.lock:
            if cfg["enabled"] and not self.mcp_token():
                try:
                    self.vault.save_mcp({"token": mcp_server.new_token()})
                except OSError as e:
                    return {"ok": False, "error": "Не удалось сохранить токен: " + mo.describe_error(e)}
            self.settings["mcp"] = cfg
            self.save_settings()
        self.mcp_apply()
        return {"ok": True, **self.mcp_info()}

    def mcp_token_action(self, b) -> dict:
        """show — показать токен (в окне он не хранится); new — выпустить новый (старый перестаёт работать сразу)."""
        with self.lock:
            if b.get("action") == "new":
                try:
                    self.vault.save_mcp({"token": mcp_server.new_token()})
                except OSError as e:
                    return {"ok": False, "error": "Не удалось сохранить токен: " + mo.describe_error(e)}
                self.mcp_error = "" if self.mcp_error.startswith("Нет токена") else self.mcp_error
            tok = self.mcp_token()
        if not tok:
            return {"ok": False, "error": "Токена ещё нет — включите доступ."}
        if b.get("action") == "new":
            self.mcp_apply()
        return {"ok": True, "token": tok, **self.mcp_info()}

    def ai_cfg(self) -> dict:
        return ai.normalize(self.settings.get("ai"))

    def ai_keys(self) -> dict:
        k = self.vault.load_ai().get("keys")
        return {p: v for p, v in k.items() if p in ai.PROVIDERS and isinstance(v, str) and v} if isinstance(k, dict) else {}

    def ai_info(self) -> dict:
        cfg, keys = self.ai_cfg(), self.ai_keys()
        pid = cfg["provider"]
        why = ai.ready(cfg, keys.get(pid, ""))
        return {"cfg": {"provider": pid, "model": ai.model_of(cfg), "base_url": cfg["base_url"], "proxy": cfg["proxy"], "models": cfg["models"]},
                "providers": [{"id": i, **{k: v[k] for k in ("title", "model", "models", "key_url", "need_key", "hint")}, "host": urlparse(v["base"]).hostname or ""}
                              for i, v in ai.PROVIDERS.items()],
                "has_key": {i: i in keys for i in ai.PROVIDERS}, "ready": not why, "why": why, "consent": bool(pid) and ai.has_consent(cfg),
                "provider_title": ai.PROVIDERS[pid]["title"] if pid else "", "host": self._ai_host(cfg),
                "route": ai.route_info(cfg), "sys_route": ai.route_info({**cfg, "proxy": ""}), "encrypted": self.vault.can_encrypt, "caps": {"ask": ai.ASK_CHARS, "doc": ai.DOC_CHARS},
                "exts": sorted(search.READABLE)}      # какие файлы можно отправить на пересказ (то же, что читает поиск)

    @staticmethod
    def _ai_host(cfg) -> str:
        try:
            base = ai.check_base(cfg["base_url"]) if cfg["provider"] == "custom" else ai.PROVIDERS[cfg["provider"]]["base"]
        except (ai.AiError, KeyError):
            return ""
        return urlparse(base).hostname or ""

    def ai_form(self, b) -> tuple[dict, str]:
        """Настройки из формы окна (ещё не сохранённые) + ключ: из формы или, если там пусто, сохранённый. Для «Проверить» и «Список моделей»."""
        cur = self.ai_cfg()

        def pick(k):
            v = b.get(k)
            return v if isinstance(v, str) else cur[k]
        pid = b.get("provider") if b.get("provider") in ai.PROVIDERS else cur["provider"]
        models = dict(cur["models"])
        if isinstance(b.get("model"), str) and b["model"].strip():
            models[pid] = b["model"]
        cfg = ai.normalize({**cur, "provider": pid, "models": models, "base_url": pick("base_url"), "proxy": pick("proxy")})
        key = b.get("key") if isinstance(b.get("key"), str) and b["key"].strip() else self.ai_keys().get(pid, "")
        return cfg, key.strip()

    def ai_settings_save(self, b) -> dict:
        key = b.get("key").strip() if isinstance(b.get("key"), str) else ""
        if key and re.search(r"\s", key):
            return {"ok": False, "error": "В ключе есть пробелы или переносы строк — скопируйте его заново, целиком."}
        cfg, _ = self.ai_form(b)
        pid = cfg["provider"]
        try:
            cfg["proxy"] = ai.check_proxy(cfg["proxy"])
            if pid == "custom" and cfg["base_url"]:
                cfg["base_url"] = ai.check_base(cfg["base_url"])
        except ai.AiError as e:
            return {"ok": False, "error": str(e)}
        if pid and b.get("consent") is True and ai.consent_token(cfg):
            cfg["consent"][pid] = ai.consent_token(cfg)
        elif pid and (b.get("consent") is False or b.get("clear_key")):
            cfg["consent"].pop(pid, None)
        with self.lock:
            if pid and (key or b.get("clear_key")):
                keys = self.ai_keys()
                if b.get("clear_key"):
                    keys.pop(pid, None)
                else:
                    keys[pid] = key
                try:
                    self.vault.save_ai({"keys": keys})
                except OSError as e:
                    return {"ok": False, "error": "Не удалось сохранить ключ: " + mo.describe_error(e)}
            self.settings["ai"] = cfg
            self.save_settings()
        return {"ok": True, **self.ai_info()}

    def _ai_client(self, b) -> tuple[ai.Client | None, str]:
        cfg, key = self.ai_form(b)
        try:
            return ai.Client(cfg, key), ""
        except ai.AiError as e:
            return None, str(e)

    def ai_models(self, b) -> dict:
        cl, why = self._ai_client(b)
        if not cl:
            return {"ok": False, "error": why}
        try:
            return {"ok": True, "models": cl.list_models()}
        except ai.AiError as e:
            return {"ok": False, "error": str(e)}

    def ai_test(self, b) -> dict:
        cl, why = self._ai_client(b)
        if not cl:
            return {"ok": False, "error": why}
        route = ai.route_info(self.ai_form(b)[0])
        t0 = time.perf_counter()
        try:
            r = cl.complete("Отвечай одним словом.", "Скажи: ок", 256)
        except ai.AiError as e:
            return {"ok": False, "error": str(e), "route": route}
        return {"ok": True, "ms": int((time.perf_counter() - t0) * 1000), "model": r["model"], "text": r["text"][:80], "route": route}

    def ai_run(self, b) -> dict:
        task = b.get("task")
        if task not in ("ask", "summary", "quiz"):
            return {"ok": False, "error": "Неизвестное действие."}
        cfg = self.ai_cfg()
        key = self.ai_keys().get(cfg["provider"], "")
        why = ai.ready(cfg, key)
        if why:
            return {"ok": False, "need_setup": True, "error": why}
        if not ai.has_consent(cfg):
            return {"ok": False, "need_consent": True, "error": "Сначала подтвердите отправку текста в настройках нейросети."}
        with self.lock:
            if any(j["state"] == "run" for j in self.ai_jobs.values()):
                return {"ok": False, "error": "Предыдущий запрос ещё выполняется — дождитесь ответа или отмените его."}
            jid = secrets.token_hex(4)
            job = {"id": jid, "task": task, "state": "run", "phase": "готовлю текст", "started": time.time(), "result": None, "error": ""}
            self.ai_jobs[jid] = job
            for old in list(self.ai_jobs)[:-6]:
                self.ai_jobs.pop(old, None)
        threading.Thread(target=self._ai_job, args=(job, cfg, key, dict(b)), daemon=True).start()
        return {"ok": True, "id": jid}

    def _ai_job(self, job, cfg, key, b):
        out = self._out()
        try:
            cl = ai.Client(cfg, key)
            if job["task"] == "ask":
                res = self._ai_ask(job, cl, out, b)
            else:
                res = self._ai_docs(job, cl, cfg, out, b)
            if job["state"] == "run":
                job["result"], job["state"] = res, "done"
                self.rep.log(f"Нейросеть ({ai.PROVIDERS[cfg['provider']]['title']}, {cl.model}): {job['task']}, отправлено ~{res.get('sent', 0)} символов.")
        except ai.AiError as e:
            if job["state"] == "run":
                job["error"], job["state"] = str(e), "error"
        except Exception as e:  # noqa: BLE001 — любой сбой — понятное сообщение в окне, а не обрыв
            log_error("нейросеть", e, self.rep)
            if job["state"] == "run":
                job["error"], job["state"] = "Внутренняя ошибка программы: " + scrub(e, 200), "error"

    def _ai_ask(self, job, cl, out, b) -> dict:
        q = str(b.get("question") or "").strip()
        if not q:
            raise ai.AiError("Введите вопрос.")
        got = self.search_index().passages(q, course=str(b.get("course") or "") or None, limit=8)
        if not got.get("ok"):
            raise ai.AiError(got.get("error") or "Поиск по материалам недоступен.")
        if not got["passages"]:
            return {"text": "", "sources": [], "nothing": True, "sent": 0}
        system, user, used = ai.build_ask(q, got["passages"])
        job["phase"] = f"жду ответ ({cl.host})"
        r = cl.complete(system, user, 1800)
        return {"text": r["text"], "truncated": r["truncated"], "model": r["model"], "sent": len(user),
                "sources": [{"n": i, "path": p["path"], "loc": p.get("loc", ""), "course": p.get("course", "")} for i, p in enumerate(used, 1)]}

    def _ai_docs(self, job, cl, cfg, out, b) -> dict:
        paths = [str(x) for x in (b.get("paths") or []) if isinstance(x, str)][:8]
        if not paths:
            raise ai.AiError("Не выбраны файлы.")
        scfg = search.normalize(self.settings.get("search"))
        files, skipped = [], []
        for rel in paths:
            t = out / rel
            if not inside(out, t) or not t.is_file():
                skipped.append({"path": rel, "why": "файл не найден"})
                continue
            try:
                blocks = search.read_blocks(t, max_pages=scfg["max_pages"], max_mb=scfg["max_mb"])
            except search.Unreadable as e:
                skipped.append({"path": rel, "why": str(e)})
                continue
            if blocks:
                files.append((rel, blocks))
            else:
                skipped.append({"path": rel, "why": "в файле нет текста (возможно, это скан — распознавать картинки программа не умеет)"})
        if not files:
            raise ai.AiError("Нечего отправлять: " + "; ".join(f"«{s['path'].rsplit('/', 1)[-1]}» — {s['why']}" for s in skipped[:3]))
        text, used, total = ai.pack_files(files)
        title = str(b.get("title") or files[0][0].rsplit("/", 1)[-1])[:200]
        job["phase"] = f"жду ответ ({cl.host})"
        if job["task"] == "summary":
            system, user = ai.build_summary(title, text)
            r = cl.complete(system, user, 2500)
            res = {"text": r["text"]}
        else:
            system, user = ai.build_quiz(title, text, b.get("count"))
            r = cl.complete(system, user, 4096)
            qs, ans = ai.split_quiz(r["text"])
            res = {"text": r["text"], "questions": qs, "answers": ans}
        res.update({"truncated": r["truncated"], "model": r["model"], "sent": len(user), "files": [f[0] for f in files], "skipped": skipped,
                    "used_chars": used, "total_chars": total})
        return res

    def ai_job_state(self, q) -> dict:
        j = self.ai_jobs.get(q.get("id", ""))
        if not j:
            return {"ok": False, "error": "Запрос не найден (программу перезапускали?)."}
        return {"ok": True, "id": j["id"], "state": j["state"], "phase": j["phase"], "secs": int(time.time() - j["started"]), "result": j["result"], "error": j["error"]}

    def ai_cancel(self, b) -> dict:
        j = self.ai_jobs.get(str(b.get("id") or ""))
        if j and j["state"] == "run":
            j["state"] = "cancelled"
        return {"ok": True}

    # ── календарь и дедлайны ──
    def cal_out(self) -> Path:
        return Path(self.settings.get("out_dir") or self.default_out)

    def cal_store(self) -> deadlines.Store:
        path = self.cal_out() / deadlines.DEADLINES_FILE
        with self.lock:
            if not self._cal or self._cal[0] != path:
                self._cal = (path, deadlines.Store(path))
            return self._cal[1]

    def cal_cfg(self) -> dict:
        return deadlines.normalize(self.settings.get("calendar"))

    def cal_view(self, q) -> dict:
        cfg = self.cal_cfg()
        out = self.cal_out()
        try:
            days = min(120, max(1, int(q.get("days") or 14)))
            course = int(q.get("course") or 0)
        except ValueError:
            days, course = 14, 0
        lessons = deadlines.load_lessons(out) if cfg["lessons"] else []
        v = deadlines.view(self.cal_store(), lessons, cfg, time.time(), days=days, show=q.get("show") or "all", course=course,
                           with_done=(q.get("done") == "1") if "done" in q else None, with_gone=q.get("gone") == "1",
                           group=self.own_group())
        note = str(v["sync"].get("note") or "")
        if "установите пакет truststore:" in note or ("HTTPSConnectionPool(" in note and "SSLError" in note):
            # Старые версии сохраняли полный текст исключения вместе с параметрами запроса.
            reason = mo.describe_error(mo.requests.exceptions.SSLError(note))
            note = f"Moodle: {reason}."
        v["sync"]["note"] = mo.scrub_log(note)
        ics = out / deadlines.CALENDAR_DIR / deadlines.ICS_FILE
        v.update({"cfg": cfg, "ics": ics.exists(), "has_lessons": bool(lessons),
                  "offline": self.login_state == "offline" or not self.client})
        return v

    def cal_write(self):
        """Пересобирает .ics и страницу (после «сделано» или смены настроек). Ошибки записи — не помеха."""
        try:
            return deadlines.write_outputs(self.cal_out(), self.cal_store(), self.cal_cfg(), group=self.own_group())
        except OSError as e:
            self.rep.log(f"Календарь: файлы не записаны ({e})", "warn")
            return {}

    def cal_done(self, b):
        ok = self.cal_store().set_done(str(b.get("id") or ""), bool(b.get("done")))
        if ok:
            self.cal_write()
            self._cal_badge_at = -99
        return {"ok": ok}

    def cal_settings_info(self):
        known = {c.id: c.fullname for c in self.courses}
        for e in self.cal_store().events.values():
            if e.get("course_id") and e.get("course"):
                known.setdefault(e["course_id"], e["course"])
        known.pop(1, None)
        return {"cfg": self.cal_cfg(), "groups": deadlines.groups_meta(),
                "courses": sorted(({"id": k, "name": v} for k, v in known.items()), key=lambda c: c["name"].lower())}

    def cal_settings_save(self, b):
        cfg = deadlines.normalize(b.get("cfg"))
        with self.lock:
            self.settings["calendar"] = cfg
            self.save_settings()
        self._cal_badge_at = -99
        return {"ok": True, "cfg": cfg, "files": self.cal_write()}

    def cal_ics(self):
        """Тело .ics для скачивания (всегда свежее из сохранённых данных)."""
        w = self.cal_write()
        return Path(w["ics"]).read_bytes() if w else b""

    def cal_page(self):
        if not self.cal_store().path.exists() or not self.cal_write():
            return {"ok": False, "error": "Страница ещё не создана — обновите сроки."}
        return {"ok": True, "path": f"{deadlines.CALENDAR_DIR}/{deadlines.PAGE_FILE}"}

    def cal_badge(self) -> int:
        """Сколько неотмеченных сроков уже просрочено или истекает сегодня — для значка на вкладке (кэш на 20 секунд)."""
        now = time.monotonic()
        if now - self._cal_badge_at < 20:
            return self._cal_badge
        try:
            v = deadlines.view(self.cal_store(), [], self.cal_cfg(), time.time(), days=1, with_done=False, group=self.own_group())
            self._cal_badge = v["counts"]["overdue"] + v["counts"]["today"]
        except Exception:
            self._cal_badge = 0
        self._cal_badge_at = now
        return self._cal_badge

    def cal_watch_tick(self):
        """Раз в несколько минут, пока открыто окно: не пора ли напомнить о сроке (без сети, по сохранённому)."""
        try:
            n = mo.calendar_watch(self.cal_out(), {**self.settings, "schedule_group": self.own_group()}, self.vault, self.rep)
            if n:
                self.rep.log(f"Календарь: напоминаний о сроках — {n}")
        except Exception as e:
            self.rep.log(f"Календарь: проверка сроков не удалась ({mo.describe_error(e)})", "warn")

    def _calendar_job(self, params):
        """Только обновить сроки из календаря Moodle (без скачивания материалов)."""
        t0 = time.monotonic()
        try:
            if not self.client:
                self.try_saved_login()
            if not self.client:
                raise mo.LoginError("нужно войти в Moodle")
            client = self.client
            client.control = self.control
            client.rep = self.rep
            r = mo.calendar_sync(client, self.cal_out(), {**self.settings, "schedule_group": self.own_group()}, self.rep)
            ncfg = news.normalize(self.settings.get("news"))
            evs = [e for e in r["events"] if ncfg["enabled"] and ncfg["track"].get(e["kind"])]
            if evs:
                try:
                    news.NewsLog(self.cal_out() / mo.NEWS_FILE).add(evs)
                    mo.deliver_news(evs, self.settings, self.vault, self.rep)
                except Exception as e:   # уведомления не должны ломать обновление сроков
                    self.rep.log(f"Уведомления о сроках не отправлены: {mo.describe_error(e)}", "warn")
            self.last_result = {"ok": r["ok"], "kind": "calendar", "aborted": None if r["ok"] else "error",
                                "text": f"{r['text']} ({mo.fmt_dur(time.monotonic() - t0)})"}
        except (mo.Stopped, KeyboardInterrupt):
            self.last_result = {"ok": False, "text": "Обновление сроков остановлено", "aborted": "stopped", "kind": "calendar"}
        except mo.SessionExpired:
            self.last_result = {"ok": False, "text": "Сессия Moodle истекла — войдите заново", "aborted": "session", "kind": "calendar"}
        except Exception as e:
            self.last_result = {"ok": False, "text": f"Календарь: {mo.describe_error(e)}", "aborted": "error", "kind": "calendar"}
            self.rep.log(self.last_result["text"], "error")
        finally:
            self._cal_badge_at = -99.0
            if self.client:
                self.client.control = self.idle_control
            if not params.get("managed"):
                with self.lock:
                    self._mark_job_idle()

    # ── правила скачивания ──
    # ── «Что нового» ──
    def news_log(self) -> news.NewsLog:
        path = Path(self.settings.get("out_dir") or self.default_out) / mo.NEWS_FILE
        with self.lock:
            if not self._news or self._news[0] != path:
                self._news = (path, news.NewsLog(path))
            return self._news[1]

    def news_unread(self) -> int:
        try:
            return self.news_log().unread(group=self.own_group())
        except OSError:
            return 0

    def news_list(self, q):
        return self.news_log().listing(kind=q.get("kind") or "", course=int(q.get("course") or 0) or 0,
                                       unread_only=q.get("unread") == "1", limit=min(int(q.get("limit") or 300), 1000),
                                       group=self.own_group())

    def news_read(self, b):
        ids = b.get("ids")
        log = self.news_log()
        group = self.own_group()
        n = log.mark_read(None if ids in (None, "all") else [str(x) for x in ids], group=group)
        if b.get("clear"):
            log.clear_read()
        return {"ok": True, "marked": n, "unread": log.unread(group=group)}

    def news_settings_info(self):
        cfg = news.normalize(self.settings.get("news"))
        sec = self.vault.load_notify()
        tok, hook = sec.get("telegram_token", ""), sec.get("webhook_url", "")
        courses = {c.id: c.fullname for c in self.courses}
        for c in self.news_log().listing(limit=1)["courses"]:
            if c["id"] and c["id"] not in courses:
                courses[c["id"]] = c["name"]
        return {"cfg": cfg, "kinds": news.kinds_meta(),
                "formats": [{"key": k, "title": v} for k, v in news.WEBHOOK_FORMATS.items()],
                "secrets": {"telegram_token": {"set": bool(tok), "hint": news.mask_secret(tok)},
                            "webhook_url": {"set": bool(hook), "hint": news.mask_url(hook)}},
                "env": {"telegram": bool(os.environ.get("MOODLE_TELEGRAM_TOKEN")), "webhook": bool(os.environ.get("MOODLE_WEBHOOK_URL"))},
                "courses": [{"id": i, "name": n} for i, n in sorted(courses.items(), key=lambda kv: kv[1].lower())]}

    def news_settings_save(self, b):
        cfg = b.get("cfg") if isinstance(b.get("cfg"), dict) else None
        errs = news.validate(cfg) if cfg is not None else []
        hook = (b.get("webhook_url") or "").strip()
        if hook and news.check_webhook_url(hook):
            errs.append(news.check_webhook_url(hook))
        if errs:
            return {"ok": False, "error": "; ".join(errs)}
        with self.lock:
            if cfg is not None:
                self.settings["news"] = news.normalize(cfg)
                self.save_settings()
            sec = self.vault.load_notify()
            tok = (b.get("telegram_token") or "").strip()
            changed = False
            if b.get("clear_telegram_token"):
                changed = sec.pop("telegram_token", None) is not None or changed
            elif tok:
                sec["telegram_token"], changed = tok, True
            if b.get("clear_webhook_url"):
                changed = sec.pop("webhook_url", None) is not None or changed
            elif hook:
                sec["webhook_url"], changed = hook, True
            if changed:
                self.vault.save_notify(sec)
        return {"ok": True}

    def news_test(self, b):
        cfg = news.normalize(self.settings.get("news"))
        chans = [c for c in (b.get("channels") or []) if c in ("toast", "telegram", "webhook")]
        if not chans:
            return {"ok": False, "error": "не выбран ни один способ уведомления"}
        ev = news.make_event("announcement", 0, "Проверка связи", "Тестовое уведомление",
                             detail="Если вы это видите — уведомления настроены верно.", key=str(time.time()))
        r = mo.send_news([ev], cfg, self.vault, self.rep, toast=True, channels=chans,
                         use_proxy=bool(self.settings.get("use_system_proxy")))
        res = {k: v for k, v in r.items() if v}
        return {"ok": all(v["ok"] for v in res.values()), "results": res}

    def rules_info(self):
        st = self.settings
        return {
            "rules": dl_rules.normalize(st.get("rules")),
            "layout_dir": st.get("layout_dir") if st.get("layout_dir") is not None else dl_rules.DEFAULT_DIR_TPL,
            "layout_file": st.get("layout_file") or dl_rules.DEFAULT_FILE_TPL,
            "meta": {
                "presets": [{"key": k, **v} for k, v in dl_rules.PRESETS.items()],
                "ext_groups": dl_rules.EXT_GROUPS,
                "mods": [{"key": k, "title": t} for k, t in dl_rules.MOD_CHOICES],
                "placeholders": dl_rules.PLACEHOLDERS,
                "layout_presets": dl_rules.LAYOUT_PRESETS,
                "defaults": dl_rules.DEFAULT_RULES,
            }}

    def rules_save(self, b):
        errs = []
        if "rules" in b:
            errs += dl_rules.validate(b["rules"])
        for k in ("layout_dir", "layout_file"):
            if k in b:
                errs += dl_rules.template_errors(str(b[k] or ""))
        if errs:
            return {"ok": False, "error": "; ".join(errs)}
        with self.lock:
            if "rules" in b:
                self.settings["rules"] = dl_rules.normalize(b["rules"])
            for k in ("layout_dir", "layout_file"):
                if k in b:
                    self.settings[k] = str(b[k] or "").strip()
            self.save_settings()
        return {"ok": True}

    def job_status(self):
        st = self.job_state
        if st != "idle" and self.control:
            if self.control.stopped:
                st = "stopping"
            elif self.control.paused:
                st = "paused"
            elif self.job_hint in ("waiting_network", "waiting_window"):
                st = self.job_hint
        return st

    # ── планировщик: Windows — schtasks, Linux — таймер systemd, macOS — LaunchAgent ──
    def schedule(self, enabled: bool, hhmm: str):
        if os.name != "nt":
            if ANDROID:
                return {"ok": False, "error": "на телефоне ночная синхронизация идёт через «Таймер и автообновление»"}
            r = desktop.schedule_set(enabled, hhmm, self._bg_command("--sync", "-y"), env=os.environ)
            if not r.get("ok"):
                return {"ok": False, "error": r.get("error") or "не получилось настроить ночную синхронизацию"}
            self.settings["schedule_on"] = bool(enabled)
            if enabled:
                self.settings["schedule_time"] = hhmm
                self.settings["schedule_exe"] = sys.executable if mo.FROZEN else ""
            self.save_settings()
            return {"ok": True}
        if not enabled:
            r = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], capture_output=True, text=True,
                               creationflags=0x08000000)
            self.settings["schedule_on"] = False
            self.save_settings()
            return {"ok": True}
        if mo.FROZEN:
            cmd = f'"{sys.executable}" --sync -y'
        else:
            # pythonw.exe — без чёрного окна консоли посреди ночи; итог придёт уведомлением и в _журнал.log
            exe = Path(sys.executable)
            quiet = exe.with_name("pythonw.exe")
            cmd = f'"{quiet if quiet.exists() else exe}" "{mo.APP_DIR / "moodle_offline.py"}" --sync -y'
        r = subprocess.run(["schtasks", "/Create", "/F", "/SC", "DAILY", "/ST", hhmm, "/TN", TASK_NAME, "/TR", cmd],
                           capture_output=True, text=True, creationflags=0x08000000)
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or r.stdout or "schtasks вернул ошибку").strip()}
        self.settings["schedule_on"] = True
        self.settings["schedule_time"] = hhmm
        self.settings["schedule_exe"] = sys.executable if mo.FROZEN else ""
        self.save_settings()
        return {"ok": True}

    def repair_schedule(self):
        """Ночная синхронизация в планировщике (Windows, systemd, LaunchAgent) хранит путь к программе. Положили новую версию в другое
        место — старая задача указывает в пустоту. Если путь сменился, пересоздаём задачу с тем же временем."""
        st = self.settings
        if ANDROID or not mo.FROZEN or not st.get("schedule_on") or st.get("schedule_exe") == sys.executable:
            return
        r = self.schedule(True, st.get("schedule_time") or "03:10")
        self.rep.log("Ночная синхронизация: путь к программе изменился, задачу в планировщике обновил." if r.get("ok")
                     else f"Ночная синхронизация: не удалось обновить задачу в планировщике ({r.get('error')}).", "info" if r.get("ok") else "warn")


# ════════════════════════════════════════════════════════════════════════════
#  ВСПОМОГАТЕЛЬНОЕ: открыть файл/папку, выбор папки
# ════════════════════════════════════════════════════════════════════════════
def open_path(p: Path, reveal=False):
    p = Path(p)
    if ANDROID:
        if p.is_dir() or reveal:            # «Открыть папку» / «Показать в папке» — как проводник на компьютере: открываем приложение «Файлы»
            folder = p if p.is_dir() else p.parent
            if not android.is_apk():
                raise OSError("папки на телефоне открывает приложение «Файлы». Путь: " + str(folder))
            if android.in_private_storage(folder, Path.home()):
                how = ("нажмите «Положить в Документы»" if android.shared_storage(Path.home())
                       else "нажмите «Разрешить доступ», а затем «Положить в Документы»")
                raise OSError("Материалы лежат в памяти приложения — «Файлы» её не показывают. Под полем «Папка для сохранения» " + how + ".")
            if not android.open_folder(folder):
                raise OSError("не удалось открыть приложение «Файлы». Папка: " + str(folder))
            return
        if not android.open_file(p):
            if android.is_apk():
                raise OSError("Не удалось открыть файл в другом приложении Android. Проверьте, есть ли приложение для этого формата.")
            raise OSError("не удалось открыть файл приложением телефона (нужен пакет termux-tools); откройте его в приложении «Файлы»")
        return
    if os.name == "nt":
        if reveal and p.exists() and p.is_file():
            subprocess.Popen(["explorer", "/select,", str(p)])
        else:
            os.startfile(str(p if p.exists() else p.parent))  # noqa
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(p)] if reveal else ["open", str(p)])
    else:
        target = p.parent if reveal and p.is_file() else p
        subprocess.Popen(["xdg-open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _tk_pick_folder(initial: str, title: str):
    try:
        import tkinter as tk
        from tkinter import filedialog
    except ImportError:
        return None
    try:
        root = tk.Tk()
    except Exception:                      # нет экрана (Linux без графики) — окна выбора нет
        return None
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    path = filedialog.askdirectory(initialdir=initial or str(Path.home()), title=title)
    root.destroy()
    return path or ""


def pick_folder(initial: str, title: str = "Куда сохранять материалы"):
    """Окно выбора папки. → путь; "" — человек отказался; None — окна выбора здесь нет (тогда путь вводят вручную).
    macOS: osascript, Linux: zenity/kdialog (desktop.py), на Windows и как запасной путь на Linux — tkinter.
    На macOS tkinter не берём: Tk там падает всегда, кроме главного потока, а запрос приходит из потока сервера."""
    initial = initial or str(Path.home())
    if os.name != "nt" and not android.is_android():
        r = desktop.pick_folder(title, initial)
        if r is not None or desktop.system() == "macos":
            return r
    return _tk_pick_folder(initial, title)


def no_picker_text() -> str:
    if desktop.system() == "linux" and not android.is_android():
        return "Окна выбора папки не нашлось: впишите путь в поле вручную (или поставьте zenity: sudo apt install zenity)."
    return "Окна выбора папки здесь нет: впишите путь в поле вручную."


EXT_MIME = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css", ".json": "application/json",
            ".html": "text/html", ".htm": "text/html", ".xml": "application/xml", ".svg": "image/svg+xml",
            ".wasm": "application/wasm", ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
            ".otf": "font/otf", ".webp": "image/webp", ".mp4": "video/mp4", ".webm": "video/webm",
            ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav", ".pdf": "application/pdf"}


def guess_ctype(name: str) -> str:
    ext = Path(name).suffix.lower()
    ct = EXT_MIME.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    return ct + "; charset=utf-8" if ct.startswith("text/") or ct in ("application/json", "application/xml") else ct


# Файлы из курсов — чужое содержимое. Страница .html или картинка .svg из вложения (форум, отзыв на работу) раньше открывалась
# с тем же адресом, что и окно программы, и её скрипт мог управлять программой: прочитать ключ окна и, например, запустить
# скачанный .exe. Теперь такие файлы отдаются «в песочнице» (CSP sandbox без allow-same-origin: у страницы чужой, пустой
# адрес — ни окна программы, ни её API, ни её хранилища), а API отвечает только запросам самого окна (Handler._same_origin).
SANDBOX_EXT = {".html", ".htm", ".xhtml", ".shtml", ".svg", ".svgz", ".xml", ".xsl", ".mht", ".mhtml"}
SANDBOX_CSP = "sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox allow-downloads allow-modals"
SANDBOX_ASSET_EXT = {".css", ".woff", ".woff2", ".ttf", ".otf"}
# Программы и сценарии из материалов программа сама не запускает (у скачанного программой файла нет пометки «из интернета»,
# и Windows не предупредит). Открыть такой файл можно только самому, из папки.
RISKY_EXT = {".exe", ".msi", ".msix", ".appx", ".bat", ".cmd", ".com", ".scr", ".pif", ".cpl", ".vbs", ".vbe", ".js", ".jse",
             ".wsf", ".wsh", ".ps1", ".psm1", ".hta", ".lnk", ".url", ".reg", ".jar", ".application", ".msc", ".sh", ".command",
             ".app", ".desktop", ".run", ".bin", ".deb", ".rpm", ".apk", ".dmg", ".pkg"}


def trusted_page(rel: str, target: Path) -> bool:
    """Свои страницы программы, которым нужен её адрес (хранилище настроек, связь с окном): просмотрщик расписания —
    своё и чужие (Расписание/index.html, Расписание/Другие группы/<код>/index.html) с отпечатком «<!--viewer:…-->» в начале
    (его пишет schedule.render_viewer)."""
    parts = rel.replace("\\", "/").split("/")
    if not (parts == [sched.SCHEDULE_DIR, "index.html"] or
            (len(parts) == 4 and parts[0] == sched.SCHEDULE_DIR and parts[1] == sched.OTHER_DIR and book.valid_slug(parts[2])
             and parts[3] == "index.html")):
        return False
    try:
        with open(target, "rb") as f:
            return re.match(rb"(?:<!DOCTYPE html>\s*)?<!--viewer:[0-9a-f]{6,40}-->", f.read(80)) is not None
    except OSError:
        return False


def inside(base: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except (ValueError, OSError):
        return False


# ════════════════════════════════════════════════════════════════════════════
#  HTTP-СЕРВЕР ИНТЕРФЕЙСА
# ════════════════════════════════════════════════════════════════════════════
APP: App | None = None
LAUNCH_TOKEN = ""
ACCOUNT_LOCK = threading.RLock()


def make_account_app(accounts, account):
    return App(accounts.directory(account), accounts.output(account), accounts=accounts, account_id=account)


def start_account_workers(app, restart=False):
    threading.Thread(target=app.heartbeat_loop, daemon=True).start()
    threading.Thread(target=app.mcp_apply, kwargs={"wait": 15.0 if restart else 5.0}, daemon=True).start()
    if not app.settings.get("no_geo_check"):
        threading.Thread(target=app.check_geo, daemon=True).start()
    threading.Thread(target=app.try_saved_login, daemon=True).start()
    threading.Thread(target=app.repair_schedule, daemon=True).start()


def account_action(app, action, account, enabled=None):
    global APP
    if action == "purge_preview":
        return inspect_account_deletion(app, account)
    with ACCOUNT_LOCK:
        if APP is not app or app.shutdown.is_set():
            return {"ok": False, "error": "Аккаунт уже изменился. Обновите окно."}
        registry = app.accounts
        if registry is None:
            return {"ok": False, "error": "Список аккаунтов недоступен."}
        if registry.purging is not None:
            return {"ok": False, "error": "Дождитесь удаления данных аккаунта."}
        ids = list(registry.data["ids"])
        active = app.account_id
        if action not in ("add", "switch", "remove", "remember", "forget_login") or (action != "add" and account not in ids):
            return {"ok": False, "error": "Аккаунт не найден."}
        if action == "switch" and active == account:
            return {"ok": True}
        if not app.auth_lock.acquire(blocking=False):
            return {"ok": False, "error": "Дождитесь окончания входа в Moodle."}
        try:
            with app.lock:
                if action in ("remember", "forget_login"):
                    if action == "remember" and not isinstance(enabled, bool):
                        return {"ok": False, "error": "Укажите, нужно ли запоминать вход."}
                    remember = action == "remember" and enabled
                    vault = app.vault if account == active else mo.Vault(registry.directory(account))
                    settings = app.settings if account == active else vault.load_settings()
                    try:
                        if not remember:
                            if account == active:
                                settings["remember"] = False
                            vault.forget()
                        elif account == active and app.client and app.login_state == "ok":
                            app.save_client_login(app.client, settings.get("username", ""))
                        updated = {**settings, "remember": remember}
                        vault.save_settings(updated)
                        settings.update(updated)
                    except OSError:
                        return {"ok": False, "error": "Не удалось изменить сохранённый вход на устройстве."}
                    return {"ok": True}
                if (app.job_state != "idle" or app.armed or app.requests_in_flight > 1
                        or app.upd_install["state"] in ("downloading", "ready", "applying") or app.closing):
                    return {"ok": False, "error": "Дождитесь завершения текущей задачи или остановите её."}
                return change_account(app, registry, ids, active, action, account)
        finally:
            app.auth_lock.release()


def inspect_account_deletion(app, account):
    registry = app.accounts
    if APP is not app or not registry or account not in registry.data["ids"] or account == app.account_id:
        return {"ok": False, "error": "Переключитесь на другой аккаунт перед удалением данных."}
    try:
        targets, out = registry.deletion_targets(account)
    except (ValueError, OSError, RuntimeError) as e:
        return {"ok": False, "error": str(e)}
    paths = [str(path) for path in targets]
    digest = hashlib.sha256(json.dumps([account, str(out), *paths]).encode()).hexdigest()
    return {"ok": True, "paths": paths, "confirmation": digest}


def purge_account(app, account, confirmation):
    with ACCOUNT_LOCK:
        if not app.accounts or app.accounts.purging is not None:
            return {"ok": False, "error": "Дождитесь удаления данных аккаунта."}
        preview = inspect_account_deletion(app, account)
        if not preview["ok"]:
            return preview
        if not isinstance(confirmation, str) or confirmation != preview["confirmation"]:
            return {"ok": False, "error": "Список данных изменился. Откройте подтверждение заново."}
        registry = app.accounts
        registry.purging = account
    try:
        registry.delete_targets([Path(p) for p in preview["paths"]])
        with ACCOUNT_LOCK:
            ids = [i for i in registry.data["ids"] if i != account]
            registry.save(app.account_id, ids)
        return {"ok": True}
    except (ValueError, OSError, RuntimeError) as e:
        return {"ok": False, "error": f"Удаление не завершено. Закройте открытые файлы и повторите. {e}"}
    finally:
        with ACCOUNT_LOCK:
            registry.purging = None


def change_account(app, registry, ids, active, action, account):
    global APP
    retired = list(registry.data.get("retired", []))
    if action == "add":
        account = registry.new_id()
        if registry.overlaps(account, registry.directory(account)):
            return {"ok": False, "error": "Выберите отдельную папку для материалов текущего аккаунта."}
        ids.append(account)
    if action == "remove":
        vault = mo.Vault(registry.directory(account))
        settings = vault.load_settings()
        out = settings.get("out_dir") or registry.output(account)
        retired.append(str(Path(out).resolve()))
        if account != registry.LEGACY:
            retired.append(str(registry.directory(account).resolve()))
        ids.remove(account)
        if not ids:
            ids.append(registry.new_id())
    new_id = (ids[0] if active == account else active) if action == "remove" else account
    replacement = make_account_app(registry, new_id) if new_id != active else None
    if action == "remove":
        vault.forget()
        mo.funlink(vault.dir / "offline.json")
        for key in ("username", "account_name", "account_user_id", "remember"):
            settings.pop(key, None)
        vault.save_settings(settings)
    registry.save(new_id, ids, retired)
    if replacement is None:
        return {"ok": True}
    replacement.keep_running = app.keep_running
    replacement.quiet_auto = app.quiet_auto
    replacement.window_seen = app.window_seen
    replacement.server_port = app.server_port
    if replacement.server_port is not None:
        try:
            write_instance_info(replacement)
        except OSError as e:
            replacement.rep.log(f"Не удалось обновить gui.json: {mo.describe_error(e)}", "warn")
    APP = replacement
    app.shutdown.set()
    app.idle_control.stop()
    app.search_ev.set()
    app.wlock.release()
    app.transfer_stop()
    if app.mcp:
        app.mcp.stop()
    start_account_workers(replacement)
    return {"ok": True, "token": replacement.token}


class Handler(BaseHTTPRequestHandler):
    server_version = "MoodleOffline"

    def log_message(self, *a):
        pass

    _started = False

    def end_headers(self):
        self._started = True
        super().end_headers()

    def _guard(self, fn):
        """Падение внутри обработчика раньше обрывало соединение без ответа, и окно писало «Программа закрыта», хотя программа
        работала. Теперь окно получает ответ 500 с причиной, а сбой попадает в errors.log и «Журнал»."""
        self._started = False
        with ACCOUNT_LOCK:
            self.app = APP
            self.app.requests_in_flight += 1
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            return                                  # окно закрыло соединение само (остановили скачивание, ушли со страницы) — не сбой
        except Exception as e:                      # noqa: BLE001
            short = log_error(self.path.split("?")[0], e, self.app.rep if self.app else None)
            if not self._started:
                try:
                    self._send(500, {"error": "Сбой внутри программы: " + short, "internal": True})
                except Exception:                   # noqa: BLE001
                    pass
        finally:
            with ACCOUNT_LOCK:
                self.app.requests_in_flight -= 1

    def do_GET(self):
        self._guard(self._do_get)

    def do_POST(self):
        self._guard(self._do_post)

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_reader_file(self, url):
        """Отдаёт файл или картинку Moodle окну программы. Картинки запоминаем (читаются и без интернета). Опасные типы
        (html, svg — в них бывают скрипты) отдаём только как скачивание и под «песочницей»."""
        res = self.app.reader_file_open(url)
        if res.get("error"):
            return self._send(res.get("code", 404), {"error": res["error"]})
        safe_hdr = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
        if res.get("path"):
            data = res["path"].read_bytes()
            return self._send(200, data, res["ct"], {"Cache-Control": "max-age=3600"})
        with self.app.reader_lock, self.app._no_wait():
            try:
                r, ct, name = self.app.reader_file_fetch(res["url"])
            except mo.ExternalLink as e:
                return self._send(502, {"error": "файл лежит на другом сайте: " + e.url})
            except Exception as e:
                return self._send(502, {"error": mo.describe_error(e)})
            try:
                if ct == "text/html" or ct == "application/xhtml+xml":
                    return self._send(502, {"error": "по этому адресу не файл, а страница"})
                inline = ct in self.app.READER_INLINE or ct.startswith(("audio/", "video/"))
                size = int(r.headers.get("Content-Length") or 0)
                self.send_response(200)
                self.send_header("Content-Type", ct if not ct.startswith("text/") else ct + "; charset=utf-8")
                if size:
                    self.send_header("Content-Length", str(size))
                disp = "inline" if inline else "attachment"
                self.send_header("Content-Disposition", f"{disp}; filename*=UTF-8''{quote(name)}")
                for k, v in safe_hdr.items():
                    self.send_header(k, v)
                if not inline:
                    self.send_header("Content-Security-Policy", "sandbox")
                self.end_headers()
                keep = ct.startswith("image/") and ct != "image/svg+xml" and (not size or size <= 5 * 1024 * 1024)
                buf, total = [], 0
                for chunk in r.iter_content(65536):
                    if not chunk:
                        continue
                    self.wfile.write(chunk)
                    if keep:
                        total += len(chunk)
                        if total > 5 * 1024 * 1024:
                            keep, buf = False, []
                        else:
                            buf.append(chunk)
                if keep and buf:
                    ip = reader.image_path(self.app.data_dir, res["url"])
                    try:
                        ip.parent.mkdir(parents=True, exist_ok=True)
                        ip.with_name(ip.name + ".ct").write_text(ct, encoding="utf-8")
                        ip.write_bytes(b"".join(buf))
                        reader.prune_files(self.app.data_dir)
                    except OSError:
                        pass
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                r.close()

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")      # защита от DNS-rebinding

    def _token_ok(self, tok: str) -> bool:
        return self._host_ok() and secrets.compare_digest(tok or "", self.app.token)

    def _launch_authorized(self, q):
        token = self.headers.get("X-Token") or q.get("t", "")
        return bool(LAUNCH_TOKEN and self._host_ok() and self._same_origin()
                    and secrets.compare_digest(token, LAUNCH_TOKEN))

    def _same_origin(self) -> bool:
        """Запрос пришёл от самого окна программы (или не из браузера: консоль, приложение .apk, вторая копия программы).
        Страница из материалов курса в песочнице или чужой сайт получают отказ, даже если узнали ключ окна."""
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        return not origin or origin == "http://" + (self.headers.get("Host") or "")

    def _authorized(self, q) -> bool:
        return self._same_origin() and self._token_ok(self.headers.get("X-Token") or q.get("t", ""))

    def _serve_files(self, rel: str, preview=False):
        """Файл из папки с материалами. Докачка частями (Range) нужна видео и аудио: без неё их нельзя перематывать."""
        out = Path(self.app.settings.get("out_dir") or self.app.default_out)
        target = out / rel
        if not rel or not inside(out, target) or not target.is_file():
            return self._send(404, {"error": "not found"})
        try:
            size = target.stat().st_size
            if preview and target.suffix.lower() in (".html", ".htm") and size <= 8 * 1024 * 1024:
                page = target.read_bytes()
                if b'<div class="mo-meta">' in page and b'</head>' in page:
                    mobile_css = mo.PAGE_MOBILE_CSS.encode("utf-8")
                    if mobile_css not in page:
                        page = page.replace(b'</head>', b'<style>' + mobile_css + b'</style></head>', 1)
                    return self._send(200, page, "text/html; charset=utf-8",
                                      {"Content-Security-Policy": SANDBOX_CSP, "Referrer-Policy": "no-referrer"})
        except OSError:
            return self._send(404, {"error": "not found"})
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)$", (self.headers.get("Range") or "").strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:                                   # «последние N байт»
                start = max(0, size - int(m.group(2)))
            if start >= size or start > end:
                return self._send(416, b"", "text/plain", {"Content-Range": f"bytes */{size}"})
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", guess_ctype(target.name))
        self.send_header("Content-Length", str(max(0, end - start + 1)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        ext = target.suffix.lower()
        if ext in SANDBOX_EXT and not trusted_page(rel, target):
            self.send_header("Content-Security-Policy", SANDBOX_CSP)
        # iSpring читает CSS слайдов через XHR, а браузер загружает шрифты через CORS из sandbox.
        if ext in SANDBOX_ASSET_EXT and self.headers.get("Origin") == "null":
            self.send_header("Access-Control-Allow-Origin", "null")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with open(target, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _lecture_info(self, rel):
        out = self.app._out()
        lecture = ispring.detect(out / rel, out)
        if not lecture:
            return None
        return lecture, lecture.player.relative_to(out.resolve()).as_posix()

    def _serve_lecture_export(self, q):
        info = self._lecture_info(q.get("path", ""))
        if not info:
            return self._send(404, {"error": "Лекция iSpring не найдена."})
        lecture, _ = info
        name = lecture.player.parent.parent.name
        try:
            fmt = q.get("format")
            document = ispring.printable(lecture, print_button=fmt == "print")
            if fmt == "print":
                return self._send(200, document, "text/html; charset=utf-8", {
                    "Content-Security-Policy": "sandbox allow-scripts allow-modals",
                    "Referrer-Policy": "no-referrer",
                })
            if fmt == "html":
                return self._send(200, document, "text/html; charset=utf-8", {
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name + '.html')}",
                })
            with tempfile.TemporaryDirectory(prefix="mo-lecture-", ignore_cleanup_errors=True) as tmp:
                source, pdf = Path(tmp) / "lecture.html", Path(tmp) / "lecture.pdf"
                source.write_bytes(document)
                ok, detail = mo.print_pdf_with_browser(source, pdf)
                if not ok:
                    self.app.rep.log(f"Экспорт PDF: {detail}", "warn")
                    return self._send(422, {"error": "Автоматический экспорт не сработал. Сохраните PDF через печать."})
                return self._send(200, pdf.read_bytes(), "application/pdf", {
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name + '.pdf')}",
                })
        except (ValueError, OSError) as e:
            return self._send(422, {"error": mo.describe_error(e)})

    def _serve_pdf_page(self, q):
        out = Path(self.app.settings.get("out_dir") or self.app.default_out)
        target = out / q.get("path", "")
        if target.suffix.lower() != ".pdf" or not inside(out, target) or not target.is_file():
            return self._send(404, {"error": "PDF не найден"})
        try:
            number = int(q.get("page", "1"))
        except ValueError:
            return self._send(400, {"error": "Неверный номер страницы"})
        try:
            render = android.render_pdf_page if android.is_apk() else search.render_pdf_page
            png, number, total = render(target, number, thumbnail=q.get("thumb") == "1")
        except (search.Unreadable, ValueError) as e:
            return self._send(422, {"error": str(e)})
        return self._send(200, png, "image/png", {"X-PDF-Page": str(number), "X-PDF-Pages": str(total)})

    def _serve_office_page(self, q):
        out = Path(self.app.settings.get("out_dir") or self.app.default_out)
        target = out / q.get("path", "")
        if target.suffix.lower() not in office_preview.FORMATS or not inside(out, target) or not target.is_file():
            return self._send(404, {"error": "Документ не найден"})
        try:
            number = int(q.get("page", "1"))
        except ValueError:
            return self._send(400, {"error": "Неверный номер страницы"})
        native = (powerpoint_preview.render(target, number)
                  if q.get("thumb") != "1" and target.suffix.lower() in (".ppt", ".pptx") else None)
        try:
            if native:
                png, number, total = native
                page = office_preview.native_slide(png)
            else:
                page, number, total = office_preview.render(target, number)
        except (ValueError, OSError) as e:
            return self._send(422, {"error": str(e)})
        return self._send(200, page, "text/html; charset=utf-8", {
            "X-Preview-Page": str(number), "X-Preview-Pages": str(total),
            "X-Preview-Layout": "powerpoint" if native else "simple",
            "Content-Security-Policy": "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'",
        })

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return {}

    def _do_get(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path in ("/", "/index.html"):
            page = (UI_DIR / "index.html").read_bytes()
            if self._authorized(q) or self._launch_authorized(q):
                boot = (f'<script>window.moProfileToken={json.dumps(self.app.token)};'
                        f'window.moAccountId={json.dumps(self.app.account_id)}</script>').encode()
                page = page.replace(b"<head>", b"<head>" + uistate.page_script(self.app.ui.get()) + boot, 1)
            return self._send(200, page, "text/html; charset=utf-8")
        if u.path == "/api/ping":
            ok = self._authorized(q) or self._launch_authorized(q)
            return self._send(200, {"ok": ok, **({"version": mo.VERSION, "pid": os.getpid()} if ok else {})})
        if u.path.startswith("/f/"):
            # Ключ — в самом адресе: относительные ссылки страницы (скрипты, стили, картинки, соседние разделы пакета)
            # получают тот же префикс сами. С «?t=» они приходили без ключа, и страницы из курсов открывались пустыми.
            tok, _, rel = u.path[3:].partition("/")
            if not self._token_ok(unquote(tok)):
                return self._send(403, {"error": "forbidden"})
            return self._serve_files(unquote(rel), preview=q.get("preview") == "1")
        if not self._authorized(q):
            return self._send(403, {"error": "forbidden"})
        if u.path == "/api/pdf/page":
            return self._serve_pdf_page(q)
        if u.path == "/api/lecture":
            info = self._lecture_info(q.get("path", ""))
            if not info:
                return self._send(200, {"ok": False})
            lecture, rel = info
            return self._send(200, {"ok": True, "width": lecture.width, "height": lecture.height,
                                    "path": rel, "name": lecture.player.parent.parent.name,
                                    "pdf": not ANDROID and bool(mo.find_browser())})
        if u.path == "/api/lecture/export":
            return self._serve_lecture_export(q)
        if u.path == "/api/office/page":
            return self._serve_office_page(q)
        if u.path == "/api/diagnostics":
            return self._send(200, self.app.rep.diagnostic_text(), "text/plain; charset=utf-8",
                              {"Content-Disposition": 'attachment; filename="moodle-offline-diagnostics.txt"'})
        if u.path == "/api/state":
            if not self.app.window_seen and android.is_apk():
                self.app.window_seen = True
                print("Окно приложения подключилось к программе", flush=True)
            return self._send(200, self.state(int(q.get("since", 0) or 0), int(q["dsince"]) if q.get("dsince", "").isdigit() else None))
        if u.path == "/api/courses":
            return self._send(200, self.app.course_list())
        if u.path == "/api/accounts":
            with ACCOUNT_LOCK:
                if self.app is not APP:
                    return self._send(403, {"error": "forbidden"})
                return self._send(200, self.app.accounts.listing())
        if u.path == "/api/course":
            return self._send(200, self.app.course_structure(int(q.get("id", 0) or 0), live=q.get("live") == "1"))
        if u.path == "/api/schedule/groups":
            return self._send(200, self.app.schedule_groups(q.get("dept") or None, bool(q.get("refresh"))))
        if u.path == "/api/schedule/excel/links":
            return self._send(200, self.app.excel_links())
        if u.path == "/api/update":
            return self._send(200, self.app.update_status())
        if u.path == "/api/schedule":
            return self._send(200, self.app.schedule_status())
        if u.path == "/api/electives":
            return self._send(200, self.app.electives_state())
        if u.path == "/api/lk":
            return self._send(200, self.app.lk_state())
        if u.path == "/api/oldver":
            return self._send(200, self.app.oldver_scan())
        if u.path == "/api/transfer":
            return self._send(200, self.app.transfer_state(include_inventory=q.get("live") != "1"))
        if u.path == "/api/rules":
            return self._send(200, self.app.rules_info())
        if u.path == "/api/news":
            return self._send(200, self.app.news_list(q))
        if u.path == "/api/mcp":
            return self._send(200, self.app.mcp_info())
        if u.path == "/api/ai":
            return self._send(200, self.app.ai_info())
        if u.path == "/api/ui":
            return self._send(200, self.app.ui.get())
        if u.path == "/api/ai/job":
            return self._send(200, self.app.ai_job_state(q))
        if u.path == "/api/notes":
            return self._send(200, self.app.notes_list(q))
        if u.path == "/api/notes/get":
            return self._send(200, self.app.notes_get(q))
        if u.path == "/api/news/settings":
            return self._send(200, self.app.news_settings_info())
        if u.path == "/api/calendar":
            return self._send(200, self.app.cal_view(q))
        if u.path == "/api/watch":
            return self._send(200, self.app.watch_info())
        if u.path == "/api/calendar/settings":
            return self._send(200, self.app.cal_settings_info())
        if u.path == "/api/calendar/ics":
            data = self.app.cal_ics()
            if not data:
                return self._send(404, {"error": "календарь ещё не создан — обновите сроки"})
            return self._send(200, data, "text/calendar; charset=utf-8",
                              {"Content-Disposition": 'attachment; filename="moodle_calendar.ics"'})
        if u.path == "/api/search":
            return self._send(200, self.app.search_query(q))
        if u.path == "/api/search/status":
            return self._send(200, self.app.search_info())
        if u.path == "/api/cover":
            r = self.app.cover(int(q.get("id", 0) or 0))
            if not r:
                return self._send(404, {"error": "no cover"})
            return self._send(200, r[0], r[1], {"Cache-Control": "max-age=86400"})
        if u.path == "/api/reader/file":
            return self._send_reader_file(q.get("url", ""))
        if u.path.startswith("/files/"):
            return self._serve_files(unquote(u.path[len("/files/"):]))
        return self._send(404, {"error": "not found"})

    def _do_post(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if not (self._authorized(q) or (u.path == "/api/quit" and self._launch_authorized(q))):
            return self._send(403, {"error": "forbidden"})
        p = u.path
        if p == "/api/bye":                  # окно закрывается (sendBeacon из pagehide): если оно не вернётся — выходим
            self.app.bye_at = time.monotonic()
            return self._send(200, {"ok": True})
        if p == "/api/transfer/upload":      # большой файл — читаем потоком, не в память
            cats = [c for c in (q.get("cats") or "").split(",") if c]
            return self._send(200, self.app.transfer_upload(self.rfile, int(self.headers.get("Content-Length") or 0), cats,
                                                       q.get("force") == "1"))
        if p == "/api/schedule/excel/upload":
            return self._send(200, self.app.excel_upload(self.rfile, int(self.headers.get("Content-Length") or 0), q.get("name", "")))
        if p == "/api/notes/attach":         # файл к заметке: тело — сам файл, номер заметки и имя — в адресе
            return self._send(200, self.app.notes_attach(self.rfile, int(self.headers.get("Content-Length") or 0), q.get("id", ""), q.get("name", "")))
        if p == "/api/lk/import":
            return self._send(200, self.app.lk_import(self.rfile, int(self.headers.get("Content-Length") or 0)))
        if p == "/api/schedule/import":
            return self._send(200, self.app.schedule_import(self.rfile, int(self.headers.get("Content-Length") or 0), q.get("name", "")))
        b = self._body()
        if p == "/api/accounts":
            if b.get("action") == "purge":
                return self._send(200, purge_account(self.app, b.get("id"), b.get("confirmation")))
            return self._send(200, account_action(self.app, b.get("action"), b.get("id"), b.get("enabled")))
        if p == "/api/calendar/page":
            return self._send(200, self.app.cal_page())
        if p == "/api/moodle/check":
            return self._send(200, self.app.probe_indicator())
        if p == "/api/login":
            return self._send(200, self.app.login(b.get("url", ""), b.get("username", ""), b.get("password", ""),
                                             bool(b.get("remember")), b.get("cookie", "")))
        if p == "/api/logout":
            return self._send(200, self.app.logout())
        if p == "/api/offline":
            self.app.go_offline(b.get("reason") or "без входа")
            return self._send(200, {"ok": True})
        if p == "/api/relogin":
            if self.app.login_state == "offline":
                self.app.login_state, self.app.client = "idle", None
            return self._send(200, {"ok": True})
        if p == "/api/refresh_courses":
            if self.app.client and self.app.job_state == "idle":
                try:
                    self.app.courses = self.app.client.get_courses()
                except Exception as e:
                    return self._send(200, {"ok": False, "error": mo.describe_error(e)})
            return self._send(200, {"ok": True})
        if p == "/api/settings":
            allowed = {"mode", "out_dir", "pdf", "zip", "course_ids", "quiet_hours", "quiet_hours_on",
                       "page_delay", "file_delay", "wait_minutes", "use_system_proxy", "original_names",
                       "index_in_mode2", "wait_for_server", "no_geo_check", "base_url", "android_wakelock", "keep_versions", "save_grades"}
            if "indicator_url" in b:
                try:
                    b["indicator_url"] = mo.normalize_probe_url(b["indicator_url"])
                except ValueError as e:
                    return self._send(200, {"ok": False, "error": str(e)})
                allowed.add("indicator_url")
            with self.app.lock:
                if self.app.settings.get("username") or self.app.settings.get("account_user_id"):
                    allowed.discard("base_url")
                if "out_dir" in b and (error := self.app.out_conflict(b["out_dir"])):
                    return self._send(200, {"ok": False, "error": error})
                indicator_changed = "indicator_url" in b and self.app.settings.get("indicator_url") != b["indicator_url"]
                for k, v in b.items():
                    if k in allowed:
                        self.app.settings[k] = v
                if indicator_changed:
                    self.app.indicator = {}
                    self.app.probe_kick = True
                if self.app.settings.get("no_geo_check"):
                    self.app.geo = {"ip": None, "cc": None, "checked": False, "warning": "", "skipped": True}
                if self.app.settings.get("quiet_hours"):
                    try:
                        mo.parse_hours(self.app.settings["quiet_hours"])
                    except ValueError as e:
                        return self._send(200, {"ok": False, "error": str(e)})
                self.app.save_settings()
            if ANDROID and "android_wakelock" in b:
                threading.Thread(target=android.wake_lock, args=(bool(b["android_wakelock"]),), daemon=True).start()
            return self._send(200, {"ok": True})
        if p == "/api/update/check":
            return self._send(200, self.app.update_check(True))
        if p == "/api/update/install":
            return self._send(200, self.app.update_install_start())
        if p == "/api/update/restart":
            return self._send(200, self.app.update_restart())
        if p == "/api/update/settings":
            return self._send(200, self.app.update_settings(b))
        if p == "/api/rules/save":
            return self._send(200, self.app.rules_save(b))
        if p == "/api/mcp/settings":
            return self._send(200, self.app.mcp_settings_save(b))
        if p == "/api/mcp/token":
            return self._send(200, self.app.mcp_token_action(b))
        if p == "/api/mcp/log_clear":
            self.app.mcp_log.clear()
            return self._send(200, {"ok": True})
        if p == "/api/ai/settings":
            return self._send(200, self.app.ai_settings_save(b))
        if p == "/api/ai/models":
            return self._send(200, self.app.ai_models(b))
        if p == "/api/ai/test":
            return self._send(200, self.app.ai_test(b))
        if p == "/api/ai/run":
            return self._send(200, self.app.ai_run(b))
        if p == "/api/ai/cancel":
            return self._send(200, self.app.ai_cancel(b))
        if p == "/api/notes/save":
            return self._send(200, self.app.notes_save(b))
        if p == "/api/notes/delete":
            return self._send(200, self.app.notes_delete(b))
        if p == "/api/notes/restore":
            return self._send(200, self.app.notes_restore(b))
        if p == "/api/notes/pin":
            return self._send(200, self.app.notes_pin(b))
        if p == "/api/notes/detach":
            return self._send(200, self.app.notes_detach(b))
        if p == "/api/notes/delete_many":
            return self._send(200, self.app.notes_delete_many(b))
        if p == "/api/notes/restore_many":
            return self._send(200, self.app.notes_restore_many(b))
        if p == "/api/news/read":
            return self._send(200, self.app.news_read(b))
        if p == "/api/news/settings":
            return self._send(200, self.app.news_settings_save(b))
        if p == "/api/news/test":
            return self._send(200, self.app.news_test(b))
        if p == "/api/calendar/done":
            return self._send(200, self.app.cal_done(b))
        if p == "/api/calendar/settings":
            return self._send(200, self.app.cal_settings_save(b))
        if p == "/api/calendar/sync":
            if self.app.geo.get("warning") and not b.get("ignore_geo") and not self.app.settings.get("no_geo_check"):
                return self._send(200, {"ok": False, "geo": self.app.geo["warning"]})
            return self._send(200, self.app.start_job({"kind": "calendar"}))
        if p == "/api/search/index":
            return self._send(200, self.app.search_start(bool(b.get("full"))))
        if p == "/api/search/stop":
            self.app.search_ev.set()
            return self._send(200, {"ok": True})
        if p == "/api/search/settings":
            return self._send(200, self.app.search_settings_save(b))
        if p == "/api/start":
            if b.get("course_ids") is not None and b.get("remember_selection", True):
                self.app.settings["course_ids"] = b["course_ids"]
                self.app.save_settings()
            if self.app.geo.get("warning") and not b.get("ignore_geo") and not self.app.settings.get("no_geo_check"):
                return self._send(200, {"ok": False, "geo": self.app.geo["warning"]})
            return self._send(200, self.app.request_download({"sync": bool(b.get("sync")), "course_ids": b.get("course_ids"),
                                                  "wait_for_server": bool(b.get("wait_for_server"))}))
        if p == "/api/ui":
            return self._send(200, self.app.ui.update(b))
        if p == "/api/settings/reset":
            return self._send(200, self.app.settings_reset(b))
        if p == "/api/schedule/source":
            return self._send(200, self.app.schedule_change_source(b))
        if p == "/api/schedule/personal":
            return self._send(200, self.app.schedule_personal_login(b))
        if p == "/api/schedule/save":
            with self.app.lock:
                for k in ("schedule_group", "schedule_sources", "schedule_pdf", "schedule_auto", "schedule_auto_range"):
                    if k in b:
                        self.app.settings[k] = b[k]
                if "schedule_group" in b:
                    self.app.settings["schedule_group"] = sched.resolve_group(str(b["schedule_group"] or "")) if b["schedule_group"] else ""
                    self.app._cal_badge_at = -99.0
                self.app.save_settings()
            if b.get("start"):
                if not self.app.own_group():
                    return self._send(200, {"ok": False, "need_group": True, "error": "сначала выберите свою группу (блок «Группа и источники»)"})
                if not sched.selected_sources(self.app.settings):
                    return self._send(200, {"ok": False, "error": "Выберите хотя бы один источник"})
                return self._send(200, self.app.start_job({"kind": "schedule", "range": b.get("range", "2weeks"),
                                                      "from": b.get("from"), "to": b.get("to")}))
            return self._send(200, {"ok": True})
        if p == "/api/schedule/other/save":
            return self._send(200, self.app.other_save(b))
        if p == "/api/schedule/other/refresh":
            return self._send(200, self.app.other_refresh(b))
        if p == "/api/schedule/other/flags":
            return self._send(200, self.app.other_flags(b))
        if p == "/api/schedule/other/delete":
            return self._send(200, self.app.other_delete(b))
        if p == "/api/schedule/profile/use":
            return self._send(200, self.app.profile_use(b))
        if p == "/api/schedule/share":
            return self._send(200, self.app.schedule_share(b))
        if p == "/api/schedule/excel/choose":
            return self._send(200, self.app.excel_choose(b))
        if p == "/api/schedule/excel/auto":
            return self._send(200, self.app.excel_auto())
        if p == "/api/transfer/serve":
            return self._send(200, self.app.transfer_serve(b.get("cats") or [], b.get("ip")))
        if p == "/api/transfer/stop":
            return self._send(200, self.app.transfer_stop())
        if p == "/api/transfer/share":
            return self._send(200, self.app.transfer_share_archive())
        if p == "/api/transfer/address":
            return self._send(200, self.app.transfer_address(b.get("ip")))
        if p == "/api/transfer/preview":
            return self._send(200, self.app.transfer_preview(b.get("address") or "", b.get("cats"), b.get("force")))
        if p in ("/api/transfer/export", "/api/transfer/pull"):
            if p.endswith("export") and not b.get("cats"):
                return self._send(200, {"ok": False, "error": "отметьте, что переносить"})
            return self._send(200, self.app.start_job({"kind": "transfer", "action": p.rsplit("/", 1)[1], "cats": b.get("cats") or [],
                                                  "address": b.get("address") or "", "force": bool(b.get("force"))}))
        if p == "/api/lk/refresh":
            return self._send(200, self.app.lk_refresh(b.get("password") or None, b.get("username") or None))
        if p == "/api/lk/clear":
            return self._send(200, self.app.lk_clear())
        if p == "/api/oldver/delete":
            return self._send(200, self.app.oldver_delete(b.get("ids")))
        if p == "/api/electives/refresh":
            for k in ("electives_url", "electives_watch", "electives_watch_hours"):
                if k in b:
                    self.app.settings[k] = b[k]
            self.app.save_settings()
            if b.get("settings_only"):
                return self._send(200, {"ok": True, "state": self.app.electives_state()})
            return self._send(200, self.app.electives_refresh(b.get("password") or None, b.get("username") or None))
        if p == "/api/reader":
            return self._send(200, self.app.reader_page(b.get("url", ""), bool(b.get("live"))))
        if p == "/api/electives/cancel":
            return self._send(200, self.app.electives_cancel())
        if p == "/api/electives/choose":
            return self._send(200, self.app.electives_choose(b.get("block"), b.get("primary") or [], b.get("backup") or [],
                                                        b.get("password") or None, b.get("username") or None))
        if p == "/api/electives/register":
            return self._send(200, self.app.electives_register(b.get("event"), b.get("password") or None, b.get("username") or None))
        if p == "/api/electives/retract":
            return self._send(200, self.app.electives_retract(b.get("reg"), b.get("password") or None, b.get("username") or None))
        if p == "/api/electives/snapshot":
            return self._send(200, self.app.electives_snapshot(b.get("password") or None, b.get("username") or None))
        if p == "/api/electives/act":
            return self._send(200, self.app.electives_act(b.get("id", ""), b.get("password") or None, b.get("username") or None))
        if p == "/api/android/action":
            return self._send(200, self.app.android_action(str(b.get("name", ""))))
        if p == "/api/folders":
            return self._send(200, self.app.folders_list(b.get("path", "")))
        if p == "/api/folders/new":
            return self._send(200, self.app.folders_new(b.get("parent", ""), b.get("name", "")))
        if p == "/api/folders/use":
            return self._send(200, self.app.folders_use(b.get("path", "")))
        if p == "/api/open_url":
            url = b.get("url", "")
            if not url.startswith(("http://", "https://")):
                return self._send(200, {"ok": False, "error": "неверный адрес"})
            opened = android.open_url(url) if ANDROID else webbrowser.open(url)
            return self._send(200, {"ok": bool(opened)})
        if p == "/api/disarm":
            self.app.stop_downloads(disarm=True)
            return self._send(200, {"ok": True})
        if p == "/api/stop":
            self.app.stop_downloads()
            return self._send(200, {"ok": True})
        if p in ("/api/pause", "/api/resume", "/api/skip"):
            c = self.app.control
            if c:
                {"/api/pause": c.pause, "/api/resume": c.resume, "/api/skip": c.skip_current}[p]()
            return self._send(200, {"ok": True})
        if p == "/api/geo":
            return self._send(200, self.app.check_geo())
        if p in ("/api/course/collection", "/api/course/collection/preview", "/api/course/collection/list"):
            out = Path(self.app.settings.get("out_dir") or self.app.default_out).resolve()
            rel = b.get("dir")
            if not isinstance(rel, str) or not rel:
                return self._send(400, {"ok": False, "error": "Выберите скачанный курс."})
            try:
                course_dir = (out / rel).resolve()
                if course_dir == out or not inside(out, course_dir):
                    return self._send(400, {"ok": False, "error": "Папка курса находится вне папки материалов."})
                if p.endswith("/list"):
                    return self._send(200, {"ok": True, "collections": mo.saved_course_collections(course_dir)})
                name = b.get("collection")
                if name is not None and (not isinstance(name, str) or not name):
                    return self._send(400, {"ok": False, "error": "Выберите подборку."})
                overrides = b.get("overrides")
                if not isinstance(overrides, dict):
                    overrides = {}
                check_new = b.get("check_new") is True
                check_categories = b.get("check_categories") is True
                user_name = self.app.user_name or self.app.settings.get("account_name") or ""
                sections = b.get("sections")
                if p.endswith("/preview"):
                    result = (mo.preview_saved_collection(course_dir, name, overrides, check_new, sections,
                                                          user_name=user_name, check_categories=check_categories) if name
                              else mo.preview_course_collection(course_dir, overrides, sections, user_name=user_name))
                    for rows in result["folders"].values():
                        for row in rows:
                            row["path"] = (course_dir / row["path"]).relative_to(out).as_posix()
                else:
                    revision = b.get("revision")
                    if not isinstance(revision, str) or not revision:
                        return self._send(400, {"ok": False, "error": "Сначала откройте предпросмотр."})
                    result = ({"path": mo.edit_saved_collection(course_dir, name, overrides, revision, check_new, sections,
                                                                user_name=user_name, check_categories=check_categories)}
                              if name else mo.export_course_collection(course_dir, revision, overrides, sections, user_name=user_name))
                    result["path"] = result["path"].relative_to(out).as_posix()
            except (OSError, ValueError, TypeError, AttributeError) as exc:
                return self._send(200, {"ok": False, "error": str(exc)})
            return self._send(200, {"ok": True, **result})
        if p == "/api/folder":
            out = self.app._out().resolve()
            target = (out / str(b.get("path") or "")).resolve()
            if target != out and not inside(out, target):
                return self._send(403, {"error": "вне папки сохранения"})
            folder = target.parent if target.is_file() else target
            try:
                entries = []
                for child in folder.iterdir():
                    if child.name.startswith(".") or not inside(out, child):
                        continue
                    is_dir = child.is_dir()
                    if is_dir or child.is_file():
                        entries.append({"name": child.name, "path": child.relative_to(out).as_posix(), "dir": is_dir})
                entries.sort(key=lambda it: (not it["dir"], it["name"].casefold()))
            except OSError:
                return self._send(200, {"ok": False, "error": "Папка недоступна", "location": str(folder)})
            return self._send(200, {"ok": True, "location": str(folder), "entries": entries,
                                    "parent": None if folder == out else folder.parent.relative_to(out).as_posix(),
                                    "selected": target.name if target.is_file() else ""})
        if p == "/api/open":
            out = Path(self.app.settings.get("out_dir") or self.app.default_out)
            rel = b.get("path", "")
            target = out / rel if rel else out
            if not inside(out, target) and target != out:
                return self._send(403, {"error": "вне папки сохранения"})
            if not target.exists():
                if rel:
                    return self._send(200, {"ok": False, "error": "файл не найден"})
                target.mkdir(parents=True, exist_ok=True)
            if not b.get("reveal") and target.is_file() and target.suffix.lower() in RISKY_EXT:
                return self._send(200, {"ok": False, "risky": True, "error": f"«{target.name}» — программа или сценарий: из окна такие файлы "
                                        "не запускаются. Если доверяете автору, откройте его сами — кнопка «Показать в папке»."})
            try:
                lecture = self._lecture_info(rel) if not b.get("reveal") and target.is_file() else None
                if lecture:
                    port = self.server.server_address[1]
                    url = f"http://127.0.0.1:{port}/f/{self.app.token}/{quote(lecture[1])}"
                    if not (android.open_url(url) if ANDROID else webbrowser.open(url)):
                        return self._send(200, {"ok": False, "error": "Не удалось открыть браузер."})
                else:
                    open_path(target, reveal=bool(b.get("reveal")))
            except Exception as e:
                return self._send(200, {"ok": False, "error": str(e)})
            return self._send(200, {"ok": True})
        if p == "/api/lecture/share":
            info = self._lecture_info(b.get("path", ""))
            if not android.is_apk() or not info:
                return self._send(200, {"ok": False, "error": "Не удалось найти лекцию для отправки."})
            lecture, rel = info
            try:
                target = self.app._out() / "Перенос" / "Лекции" / hashlib.sha256(rel.encode()).hexdigest()[:16] / (
                    lecture.player.parent.parent.name + ".html")
                mo.write_text_atomic(target, ispring.printable(lecture).decode("utf-8"))
                if android.share_file(target):
                    return self._send(200, {"ok": True})
            except (ValueError, OSError) as e:
                return self._send(200, {"ok": False, "error": mo.describe_error(e)})
            return self._send(200, {"ok": False, "error": "Не удалось открыть меню отправки."})
        if p == "/api/watch/settings":
            return self._send(200, self.app.watch_save(b.get("cfg") or {}))
        if p == "/api/watch/audit":
            return self._send(200, self.app.watch_audit())
        if p == "/api/watch/run":
            return self._send(200, self.app.auto_run())
        if p == "/api/watch/autostart":
            return self._send(200, self.app.autostart_set(bool(b.get("enabled"))))
        if p == "/api/data/seen":
            datadir.mark_seen(self.app.data_dir)
            return self._send(200, {"ok": True})
        if p == "/api/data/import":
            path = (b.get("path") or "").strip() or pick_folder(str(mo.APP_DIR.parent), "Папка прежней версии (с .moodle_offline)")
            if path is None:
                return self._send(200, {"ok": False, "error": no_picker_text()})
            if not path:
                return self._send(200, {"ok": False, "cancelled": True})
            return self._send(200, self.app.data_import(path))
        if p == "/api/pick_folder":
            path = pick_folder(self.app.settings.get("out_dir", ""))
            if path:
                if error := self.app.out_conflict(path):
                    return self._send(200, {"ok": False, "error": error})
                self.app.settings["out_dir"] = path
                self.app.save_settings()
            return self._send(200, {"ok": bool(path), "path": path or "", **({"error": no_picker_text()} if path is None else {})})
        if p == "/api/schedule":
            return self._send(200, self.app.schedule(bool(b.get("enabled")), b.get("time", "03:00")))
        if p == "/api/restart":
            return self._send(200, self.app.restart())
        if p == "/api/quit":
            if self.app.control:
                self.app.control.stop()
            if b.get("why") == "replaced":
                # просит новая версия: окну нужно успеть увидеть «closing» и закрыться само, потом уже выключаем сервер
                self.app.closing = "replaced"
                threading.Timer(CLOSE_GRACE, self.app.shutdown.set).start()
            else:
                self.app.shutdown.set()
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})

    def state(self, since, dsince=None):
        self.app.note_poll()
        snap = self.app.rep.snapshot(since, dsince)
        st = self.app.settings
        return {
            "version": mo.VERSION, "closing": self.app.closing, "closing_why": self.app.closing_why, "can_restart": not ANDROID,
            "login": {"state": self.app.login_state, "error": self.app.login_error, "user": self.app.user_name,
                      "base": self.app.client.base if self.app.client else st.get("base_url"), "username": st.get("username", ""),
                      "remember": bool(st.get("remember", True)), "can_encrypt": self.app.vault.can_encrypt,
                      "offline": self.app.offline if self.app.login_state == "offline" else None,
                      "has_cache": self.app.OFFLINE_FILE.exists()},
            "net": {**self.app.net, "checking": self.app.probe_lock.locked()}, "indicator": self.app.indicator_state(),
            "geo": self.app.geo,
            "job": {**self.app.download_queue_info(), "kind": self.app.job_kind,
                    "started": self.app.job_started, "finished": self.app.job_finished,
                    "result": self.app.last_result, "auto_section": self.app.auto_section, **snap},
            "settings": {**{k: st.get(k) for k in ("mode", "out_dir", "pdf", "zip", "course_ids", "quiet_hours",
                                                   "quiet_hours_on", "schedule_on", "schedule_time", "wait_for_server",
                                                   "use_system_proxy", "original_names", "index_in_mode2", "no_geo_check", "android_wakelock",
                                                   "indicator_url")},
                         "keep_versions": bool(st.get("keep_versions", True)), "save_grades": bool(st.get("save_grades", True))},
            "platform": os.name, "system": "android" if ANDROID else desktop.system(), "android": ANDROID, "android_info": self.app.android_info() if ANDROID else None, "browser_pdf": bool(mo.find_browser()),
            "news_unread": self.app.news_unread(),
            "update": self.app.update_brief(),
            "cal_badge": self.app.cal_badge(),
            "search": self.app.search_progress(),
            "data": self.app.data_info(),
        }


# ════════════════════════════════════════════════════════════════════════════
#  ЗАПУСК
# ════════════════════════════════════════════════════════════════════════════
def find_app_browser():
    b = mo.find_browser()
    return str(b) if b else None


def open_window(url: str):
    if ANDROID:
        if not android.open_url(url):
            print("Откройте адрес в браузере телефона (нажмите и подержите — «Копировать»).")
        return
    b = find_app_browser()
    if b:
        prof = mo.DATA_DIR / "window-profile"
        prof.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.Popen([b, f"--app={url}", f"--user-data-dir={prof}", "--no-first-run",
                              "--no-default-browser-check", "--window-size=1320,880", "--disable-extensions"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except OSError:
            pass
    webbrowser.open(url)


def running_instance():
    """Уже запущенная копия программы (по gui.json + проверка связи). → {url, port, token, version, pid} или None.
    version — None, если копия настолько старая, что не сообщает версию."""
    info = mo.DATA_DIR / "gui.json"
    try:
        d = json.loads(info.read_text(encoding="utf-8"))
        token = d.get("launch_token") or d["token"]
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{d['port']}/api/ping?t={token}", timeout=2) as r:
            j = json.loads(r.read())
        if j.get("ok"):
            return {"url": f"http://127.0.0.1:{d['port']}/?t={token}", "port": d["port"], "token": token,
                    "version": j.get("version"), "pid": j.get("pid") or d.get("pid")}
    except Exception:
        return None
    return None


def write_instance_info(app):
    mo.write_text_atomic(mo.DATA_DIR / "gui.json", json.dumps({
        "port": app.server_port, "token": app.token, "launch_token": LAUNCH_TOKEN, "pid": os.getpid()}))


def existing_instance():
    r = running_instance()
    return r["url"] if r else None


class _WinApi:
    """Окна Windows через ctypes (без сторонних библиотек): список видимых окон верхнего уровня и «закрыть как кнопкой ×»."""
    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ct, self.wt = ctypes, wintypes
        self.u = ctypes.windll.user32

    def windows(self):
        ct, wt, u = self.ct, self.wt, self.u
        out = []
        proc = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def cb(hwnd, _lp):
            if u.IsWindowVisible(hwnd):
                n = u.GetWindowTextLengthW(hwnd)
                title = ct.create_unicode_buffer(n + 1)
                u.GetWindowTextW(hwnd, title, n + 1)
                cls = ct.create_unicode_buffer(256)
                u.GetClassNameW(hwnd, cls, 256)
                out.append((hwnd, title.value, cls.value))
            return True
        u.EnumWindows(proc(cb), 0)
        return out

    def close(self, hwnd):
        self.u.PostMessageW(hwnd, 0x0010, 0, 0)         # WM_CLOSE — то же, что нажать «×»


def close_old_windows(title: str = "Moodle Offline", api=None) -> int:
    """Windows: закрыть окна прежней копии программы. Окно-приложение — отдельное окно Edge/Chrome, и копии до 1.17.1 сами его
    не закрывали: после обновления оставалось пустое окно «Программа закрыта — перезапустите её». Берём только окна Chromium
    (класс Chrome_WidgetWin_1) с заголовком ровно «Moodle Offline»: у обычной вкладки заголовок длиннее («… — Microsoft Edge»).
    Зовём, когда прежняя копия уже ушла, а своё окно ещё не открыто. Любой сбой — тихо (окно тогда закроют вручную).
    → сколько окон закрыто."""
    try:
        if api is None:
            if os.name != "nt":
                return 0
            api = _WinApi()
        n = 0
        for hwnd, t, cls in api.windows():
            if t == title and cls == "Chrome_WidgetWin_1":
                api.close(hwnd)
                n += 1
        return n
    except Exception:
        return 0


def hand_off(old: dict, timeout: float = 75.0) -> bool:
    """Новая версия просит прежнюю (ещё работающую в фоне) закрыться и ждёт, пока та освободит место. → True, если место свободно.
    Иначе (раньше так и было) запуск новой версии просто открывал окно старой, и казалось, что обновление «не встало»."""
    import urllib.request
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{old['port']}/api/quit?t={old['token']}", data=b'{"why": "replaced"}', method="POST",
                                     headers={"Content-Type": "application/json", "X-Token": old["token"]})
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass                                        # возможно, она уже закрывается — это видно ниже
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        cur = running_instance()
        if not cur:
            if close_old_windows():                   # окно прежней копии (в нём ещё «Программа закрыта») — закрываем за неё
                time.sleep(1.5)                       # браузеру нужно успеть закрыться: свежий запуск с тем же профилем в этот миг мог бы потеряться
            return True
        if cur["port"] != old["port"]:
            return True                               # место уже занято другой копией: её окно не трогаем
        time.sleep(0.5)
    return False


def gui_main(no_window=False, port=0, keep_running=False, on_ready=None, *, background_watch=False, quiet_auto=False):
    global APP, LAUNCH_TOKEN
    mo.ensure_console_utf8()
    mo.load_env()
    migrated = mo.prepare_data_dir()
    restart = os.environ.pop("MOODLE_OFFLINE_RESTART", "") == "1"      # нас запустила кнопка «Перезапустить»: прежнюю копию нужно заменить, а не открывать её окно
    old = running_instance() if not no_window or background_watch else None
    if old:
        if background_watch:
            return 0
        ov = old.get("version")
        if not restart and (ov == mo.VERSION or (ov and updater.is_newer(ov, mo.VERSION))):
            # та же (или более новая) версия уже работает — просто открываем её окно
            print("Программа уже запущена — открываю окно." if ov == mo.VERSION else
                  f"Уже работает более новая версия {ov} (этот файл — {mo.VERSION}) — открываю её окно.")
            open_window(old["url"])
            return 0
        # прежняя версия ещё работает (например, свёрнута или докачивает): просим её закрыться и запускаем эту
        print("Перезапуск: прошу прежнюю копию закрыться (текущая загрузка остановится и продолжится позже)." if restart else
              f"Работает прежняя версия {ov or 'старее 1.16.2'} — прошу её закрыться (текущая загрузка остановится и продолжится позже).")
        if not hand_off(old):
            print("Прежняя версия не закрылась за 75 секунд — открываю её окно. Закройте её кнопкой «Остановить программу» и запустите новую снова.")
            open_window(old["url"])
            return 1
    if getattr(sys, "frozen", False):
        updater.cleanup_later(os.path.abspath(sys.executable))  # остатки обновления рядом с программой (прежний файл, недокачанное); с повторами: прежний процесс ещё завершается
    accounts = Accounts(mo.DATA_DIR, mo.DEFAULT_OUT)
    APP = make_account_app(accounts, accounts.data["active"])
    APP.quiet_auto = quiet_auto
    LAUNCH_TOKEN = secrets.token_urlsafe(18)
    if migrated:
        APP.rep.log(f"Данные прошлой версии перенесены из {migrated['from']} (файлов: {migrated['files']}). Старая папка осталась как была.")
    srv = QuickHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}/?t={LAUNCH_TOKEN}"
    APP.server_port = port
    write_instance_info(APP)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    if keep_running:
        APP.keep_running = True
    start_account_workers(APP, restart)
    if on_ready:
        on_ready(url)         # приложение .apk получает адрес окна (ключ доступа в журнал не пишем)
    if android.is_apk():
        print(f"{mo.APP_NAME} {mo.VERSION}: сервер приложения запущен.")
        if APP.settings.get("android_wakelock"):
            android.wake_lock(True)
    elif ANDROID:
        print(f"{mo.APP_NAME} {mo.VERSION}: программа запущена в Termux.")
        print(f"Откройте в браузере телефона: {url}")
        print("Закрыть вкладку можно — программа продолжит работать. Остановить: Ctrl+C здесь или кнопка «Остановить программу» в окне.")
        if APP.settings.get("android_wakelock"):
            android.wake_lock(True)
    elif background_watch:
        print("Автообновление запущено в фоне. Чтобы открыть окно, запустите Moodle Offline.")
    else:
        print(f"{mo.APP_NAME} {mo.VERSION}: интерфейс открыт в отдельном окне.")
        print(f"Если окно не появилось, откройте в браузере: {url}")
        print("Это окно консоли можно свернуть. Закроете окно программы — консоль закроется сама (после загрузки)." if not APP.keep_running
              else "Закрыть вкладку можно — программа продолжит работать. Остановить: Ctrl+C.")
    if not no_window:
        open_window(url)
    try:
        while True:
            APP.shutdown.wait(1)
            with ACCOUNT_LOCK:
                if APP.shutdown.is_set():
                    break
    except KeyboardInterrupt:
        if APP.control:
            APP.control.stop()
    # ждём аккуратного завершения загрузки (состояние сохраняется)
    if APP.job_thread and APP.job_thread.is_alive():
        APP.job_thread.join(timeout=30)
    srv.shutdown()
    if ANDROID and APP.settings.get("android_wakelock"):
        android.wake_lock(False)
    try:
        (mo.DATA_DIR / "gui.json").unlink()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv and argv[0] not in ("--no-window", "--port", "--keep-running"):
        # любые параметры консольной версии: python gui.py --sync  (так же работает собранный .exe)
        sys.exit(mo.cli_main(argv))
    nw = "--no-window" in argv
    prt = int(argv[argv.index("--port") + 1]) if "--port" in argv else 0
    sys.exit(gui_main(no_window=nw, port=prt, keep_running="--keep-running" in argv))
