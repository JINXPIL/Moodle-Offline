"""Расписание: своя группа и чужие группы через окно программы (настоящий локальный сервер gui.py + макет schedule.sevsu.ru).
Ошибки, которые здесь ловятся (1.27.0):
- у нового пользователя «своей» по умолчанию была группа автора программы (ИБ/б-25-2-о);
- после смены своей группы пары прежней группы оставались в расписании (и её название — в заголовке);
- группа, которой нет на сайте, оставляла пустую запись в списке «Другие группы»."""
import os, sys, json, shutil, tempfile, threading, time, urllib.request, urllib.error
from contextlib import nullcontext
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch as stub
import _root
from mock_schedule import MockSchedule, patch, GROUPS

BASE = Path(tempfile.gettempdir()) / "mo_sched_groups"
shutil.rmtree(BASE, ignore_errors=True); (BASE / "data").mkdir(parents=True)
OUT = BASE / "out"; OUT.mkdir()
os.environ["MOODLE_OFFLINE_DATA"] = str(BASE / "data")
BASE_SETTINGS = {"no_geo_check": True, "update": {"auto": False}, "watch": {"check": {"enabled": False}}, "out_dir": str(OUT),
                 "page_delay": "0", "schedule_pdf": False, "schedule_sources": ["schedule"]}
(BASE / "data" / "settings.json").write_text(json.dumps(BASE_SETTINGS), encoding="utf-8")

FAILS = []
def check(n, c, x=""):
    print(("PASS " if c else "FAIL ") + n + (f"  [{x}]" if (x and not c) else ""))
    if not c: FAILS.append(n)

import moodle_offline as mo, schedule as sched, sch_book as book, gui
mo.find_browser = lambda *a, **k: None          # без фонового браузера: снимки PDF и рендер страниц в тесте не нужны
M = MockSchedule().start(); patch(sched, M)
APP = gui.APP = gui.App()
from http.server import ThreadingHTTPServer
srv = ThreadingHTTPServer(("127.0.0.1", 0), gui.Handler); srv.daemon_threads = True
threading.Thread(target=srv.serve_forever, daemon=True).start()
PORT, TOK = srv.server_address[1], APP.token

def call(path, body=None):
    url = f"http://127.0.0.1:{PORT}{path}" + ("&" if "?" in path else "?") + "t=" + TOK
    req = urllib.request.Request(url, data=(json.dumps(body).encode() if body is not None else None), method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=30) as r: return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e: return json.loads(e.read() or b"null")

def wait_idle(secs=60):
    for _ in range(secs * 10):
        if APP.job_state == "idle": return APP.last_result or {}
        time.sleep(0.1)
    return {"timeout": True}

def subjects(rel):
    d = json.loads((OUT / rel / "schedule.json").read_text(encoding="utf-8"))
    return {le["subject"].split(" · ")[-1] for le in d["lessons"]}, d["meta"].get("group", "")

try:
    # 1. новый пользователь: группа не выбрана — не подставляем чужую (автора программы)
    s = call("/api/schedule")
    check("новый пользователь: своя группа не выбрана (раньше подставлялась ИБ/б-25-2-о)", s.get("group") == "" and s.get("need_group") is True, f"group={s.get('group')!r} need={s.get('need_group')!r}")
    check("…и в списке расписаний «Моё» без чужого названия", (s.get("profiles") or [{}])[0].get("title") in ("", "Моя группа"), str((s.get("profiles") or [{}])[0].get("title")))
    r = call("/api/schedule/save", {"start": True, "range": "2weeks"})
    check("без группы «Сохранить для офлайна» просит выбрать группу, а не качает чужую", r.get("ok") is False and "групп" in (r.get("error") or ""), str(r))

    # 2. своя группа ИБ/б-25-2-о: выбрали и сразу скачали
    r = call("/api/schedule/save", {"schedule_group": "ИБ/б-25-2-о", "start": True, "range": "month"})
    check("выбор своей группы запускает скачивание", r.get("ok") is True, str(r))
    res = wait_idle()
    got, name = subjects("Расписание")
    check("своя группа скачана: только её пары", res.get("ok") and got == {"ИБ/б-25-2-о"}, f"{res} {got}")

    # 3. сменили свою группу на ПИ/б-24-1-о: пока не скачали — окно знает, что сохранено расписание прежней группы
    r = call("/api/schedule/save", {"schedule_group": "ПИ/б-24-1-о"})
    s = call("/api/schedule")
    check("после смены группы окно видит, что сохранено расписание прежней", s.get("stale_group") == "ИБ/б-25-2-о", str(s.get("stale_group")))
    check("…а «Моё» в списке подписано выбранной группой", s["profiles"][0]["title"] in ("ПИ/б-24-1-о", "pi-b-24-1-o"), s["profiles"][0]["title"])
    r = call("/api/schedule/save", {"start": True, "range": "2weeks"}); wait_idle()
    got, name = subjects("Расписание")
    check("после скачивания новой группы пар прежней (ИБ) не осталось", got == {"ПИ/б-24-1-о"}, str(got))
    check("и в заголовке страницы — новая группа", name == "ПИ/б-24-1-о", name)
    check("признак «сохранена прежняя группа» снят", not call("/api/schedule").get("stale_group"))
    # личное расписание (timetable) прежней группы тоже не подмешивается
    tt = OUT / "Расписание" / "data" / "timetable.json"
    tt.write_text(json.dumps({"source": "timetable", "group": "ib-b-25-2-o", "covered": [["2026-11-16", "2026-11-22"]],
                              "lessons": [{"date": "2026-11-18", "start": "17:20", "end": "18:50", "subject": "Чужая пара · ИБ/б-25-2-о", "type": "Лекция", "src": ["timetable"]}]},
                             ensure_ascii=False), encoding="utf-8")
    sched.build_outputs(OUT / "Расписание", "pi-b-24-1-o", None, own=True)
    got, _ = subjects("Расписание")
    check("файл источника, записанный для прежней группы, при сборке пропускается", got == {"ПИ/б-24-1-о"}, str(got))

    # 4. чужая группа: добавилась, скачалась, своё не тронуто
    r = call("/api/schedule/other/save", {"group": "ИБ/б-25-1-о", "range": "2weeks"})
    check("чужая группа добавляется", r.get("ok") and r.get("slug") == "ib-b-25-1-o", str(r))
    res = wait_idle()
    got, _ = subjects("Расписание/Другие группы/ib-b-25-1-o")
    check("у чужой группы — только её пары", res.get("ok") and got == {"ИБ/б-25-1-о"}, f"{res} {got}")
    check("своё расписание при этом не изменилось", subjects("Расписание")[0] == {"ПИ/б-24-1-о"})
    ids = [p["id"] for p in call("/api/schedule")["profiles"]]
    check("в списке: своё и добавленная группа", ids == ["own", "ib-b-25-1-o"], str(ids))
    check("свою группу как «чужую» добавить нельзя", call("/api/schedule/other/save", {"group": "ПИ/б-24-1-о"}).get("ok") is False)

    # 5. группы нет на сайте — понятная ошибка, и пустой записи в списке не остаётся
    r = call("/api/schedule/other/save", {"group": "XX/б-99-9-о", "range": "2weeks"})
    res = wait_idle()
    check("несуществующая группа: загрузка заканчивается ошибкой", res.get("ok") is False, str(res))
    check("…с понятным текстом (группы нет на сайте)", "не найден" in (res.get("text") or "") or "нет на сайте" in (res.get("text") or ""), res.get("text", ""))
    ids = [p["id"] for p in call("/api/schedule")["profiles"]]
    check("…и пустая запись не остаётся в списке", ids == ["own", "ib-b-25-1-o"], str(ids))
    check("…и папки для неё не осталось", not (OUT / "Расписание" / "Другие группы" / "xx-b-99-9-o").exists())

    # 5б. своя группа с опечаткой: понятная ошибка, а не «сохранено 0 пар»
    call("/api/schedule/save", {"schedule_group": "ЯЯ/б-00-0-о", "start": True, "range": "2weeks"}); res = wait_idle()
    check("своя группа, которой нет на сайте: загрузка — ошибка с понятным текстом", res.get("ok") is False and "нет на сайте" in res.get("text", ""), str(res))
    call("/api/schedule/save", {"schedule_group": "ПИ/б-24-1-о"})

    # 6. старый пользователь, который группу явно не выбирал (раньше работала подстановка ИБ): группа берётся из сохранённого расписания
    APP.settings.pop("schedule_group", None); APP.save_settings()
    d = OUT / "Расписание" / "data" / "schedule.json"; j = json.loads(d.read_text(encoding="utf-8")); j["group"] = "ib-b-25-2-o"; d.write_text(json.dumps(j, ensure_ascii=False), encoding="utf-8")
    s = call("/api/schedule")
    check("группа без явного выбора берётся из сохранённого расписания (старые установки не теряют своё)", s.get("group") == "ib-b-25-2-o" and APP.settings.get("schedule_group") == "ib-b-25-2-o", str(s.get("group")))

    check("зимняя сессия охватывает январские недели",
          sched.resolve_range("session", today=date(2026, 12, 2)) == (date(2026, 12, 1), date(2027, 1, 31)))
    check("ссылка источника содержит код группы, а не шаблон",
          s["sites"]["schedule"].endswith("/groups/ib-b-25-2-o"))
    opened = []
    old_android, old_open = gui.ANDROID, gui.android.open_url
    try:
        gui.ANDROID = True
        gui.android.open_url = lambda url: opened.append(url) or True
        target = s["sites"]["timetable"]
        response = call("/api/open_url", {"url": target})
        check("источник расписания передаётся Android как внешний адрес", response["ok"] and opened == [target])
    finally:
        gui.ANDROID, gui.android.open_url = old_android, old_open
    personal = """<h3>Понедельник • 11 января</h3>
    <ol start="2"><li>I подгруппа:<br>Электротехника. Зачет, Иванов И. И. (VII-A-36)</li></ol>
    <h3>Вторник • 12 января</h3><p>В этот день нет занятий</p>
    <h3>Среда • 13 января</h3><ol><li>Теория информации. Зачет дифференцированный, Иванов И. И.</li></ol>
    <h3>Четверг • 14 января</h3><p>В этот день нет занятий</p>
    <h3>Пятница • 15 января</h3><ol><li value="6">Защита программ. Консультация перед экзаменом, Иванов И. И.</li></ol>
    <h3>Суббота • 16 января</h3><p>В этот день нет занятий</p>"""
    j = sched.ScheduleJob(OUT, "ib-b-25-2-o", ["schedule"], APP.rep, mo.Control(), pdf=False, page_delay=(0, 0))
    parsed = j._personal_week(personal, date(2027, 1, 11)) or []
    check("личное расписание: виды сессии, номер пары и подгруппа из HTML",
          [(p["type"], p["kind"], p["pair"], p["subgroup"]) for p in parsed] == [
              ("Зачёт", "exam", 2, "1"), ("Дифференцированный зачёт", "exam", 1, ""),
              ("Консультация перед экзаменом", "exam", 6, "")], str(parsed))
    check("личное расписание: смешанные даты не принимаются",
          j._personal_week(personal.replace("16 января", "23 января"), date(2027, 1, 11)) is None)
    check("личное расписание: день с недогруженными парами не считается пустым",
          j._personal_week(personal.replace("<p>В этот день нет занятий</p>", "", 1), date(2027, 1, 11)) is None)
    refreshed = personal.replace("VII-A-36", "VII-A-37")
    readings = iter([personal, refreshed, refreshed])
    answer = j._confirmed_schedule(lambda _: j._personal_answer(next(readings), date(2027, 1, 11)))
    check("личное расписание: новое место пары принято только после совпадения двух чтений",
          answer is not None and answer[1][0]["room"] == "VII-A-37")
    browser = Mock()
    browser.html.side_effect = [personal, personal, refreshed, refreshed]
    browser.url.return_value = "https://timetable.sevsu.ru/timetablestudent"
    portal = Mock(diag=[])
    portal.cookies.return_value = []
    j.checked_weeks = set()
    with stub("cdp.open_authed", return_value=nullcontext(browser)):
        from_browser = j._personal_browser(browser.url.return_value, [(20, date(2027, 1, 11))], portal)
    check("личное расписание: браузер дважды перезагрузил страницу, сохранилась подтверждённая аудитория",
          sum(args == ("Page.reload", {"ignoreCache": True}) for args, _ in browser.call.call_args_list) == 2
          and from_browser and from_browser[0]["room"] == "VII-A-37")
    browser.reset_mock()
    browser.html.side_effect = [personal, personal, personal, personal]
    browser.try_eval.return_value = ""
    j.checked_weeks = set()
    with stub("cdp.open_authed", return_value=nullcontext(browser)):
        from_browser = j._personal_browser(browser.url.return_value,
                                           [(19, date(2027, 1, 4)), (20, date(2027, 1, 11))], portal)
    check("личное расписание: неделя без кнопки пропускается сразу, следующая проверяется",
          browser.try_eval.call_count == 1
          and sum(args == ("Page.reload", {"ignoreCache": True}) for args, _ in browser.call.call_args_list) == 1
          and j.checked_weeks == {date(2027, 1, 11)} and bool(from_browser))
    browser.reset_mock()
    browser.html.side_effect = ["", "", "", personal, personal]
    browser.try_eval.return_value = "click"
    j.checked_weeks = set()
    with stub("cdp.open_authed", return_value=nullcontext(browser)):
        from_browser = j._personal_browser(browser.url.return_value, [(20, date(2027, 1, 11))], portal)
    check("личное расписание: ожидаем обновления страницы после клика по неделе",
          browser.try_eval.call_count == 1 and j.checked_weeks == {date(2027, 1, 11)} and bool(from_browser))

    exam = {"date": "2027-01-18", "n": 5, "lesson": "Защита программ и данных", "type": "6", "subgroup": 1}
    old_exam = dict(exam, date="2027-01-25", lesson="Физические основы защиты информации")
    M.week_rows.update({21: [exam], 22: [old_exam]})
    initial = j.run("custom", "2027-01-18", "2027-01-31")
    downloaded = sched.load_merged(j.root, j.group)
    check("зачёты и экзамены за пределами списка опубликованных недель запрашиваются напрямую",
          M.week_requests[-4:] == [(21, "no-cache")] * 2 + [(22, "no-cache")] * 2 and
          {p["date"] for p in downloaded if p["kind"] == "exam"} == {"2027-01-18", "2027-01-25"})
    j.pdf, j.browser = True, "browser"
    j.progress = APP.rep.schedule_progress
    with stub.object(j, "_sevsu_pdfs", side_effect=lambda *args: check(
            "пары новой недели уже доступны в офлайне к началу снимков PDF",
            any(p["date"] == "2027-01-18" and p["room"] == "I-A-500" for p in
                json.loads((j.root / "schedule.json").read_text(encoding="utf-8"))["lessons"]))):
        M.week_rows[21] = [dict(exam, location="I-A-500")]
        j.run("custom", "2027-01-18", "2027-01-24")
    check("текущий шаг расписания доступен опросу интерфейса",
          call("/api/state")["job"]["schedule_step"]["step"] == "Сохраняю расписание")
    j.pdf, j.browser = False, None
    downloaded = sched.load_merged(j.root, j.group)
    # Неделя 21 в ответе за неделю 22, даже если одна из записей датирована правильно.
    M.week_rows.update({21: None, 22: [exam, dict(old_exam, lesson="Подмешанная запись")]})
    result = j.run("custom", "2027-01-18", "2027-01-31")
    check("сбой и смешанный ответ не перезаписывают сохранённые недели",
          sched.load_merged(j.root, j.group) == downloaded and M.week_requests[-6:] ==
          [(21, "no-cache")] * 3 + [(22, "no-cache")] * 3 and
          "18.01" in result["note"] and "25.01" in result["note"] and not initial["note"])

    def reply(*rows, **meta):
        return {"ok": True, "schedule": rows, **meta}

    replacement = dict(exam, location="I-A-200")
    additional = dict(exam, n=6, lesson="Консультация")
    M.week_replies[21] = [reply(exam), reply(replacement, additional, last_update="2027-01-17T17:00:00Z"),
                          reply(additional, replacement, last_update="2027-01-17T17:00:00Z")]
    j.run("custom", "2027-01-18", "2027-01-24")
    confirmed = sched.load_merged(j.root, j.group)
    check("переставленные строки совпадают, исправленные данные сохраняются",
          any(p.get("room") == "I-A-200" for p in confirmed) and any(p["subject"] == "Консультация" for p in confirmed))
    M.week_replies[21] = [reply(replacement), reply(exam), reply(additional)]
    M.week_replies[22] = [reply(old_exam, group_name="ПИ/б-24-1-о")] * 3
    j.run("custom", "2027-01-18", "2027-01-31")
    check("три расходящихся ответа и другая группа не меняют копию",
          sched.load_merged(j.root, j.group) == confirmed)
    M.week_replies[21] = [reply(exam, last_update="2027-01-16T17:00:00Z")] * 3
    j.run("custom", "2027-01-18", "2027-01-24")
    check("даже одинаковые ответы с более старой отметкой СевГУ не откатывают расписание",
          sched.load_merged(j.root, j.group) == confirmed)
    M.week_replies[21] = [reply(), reply(), reply()]
    # Неделя 20 опубликована, поэтому два одинаковых пустых ответа означают отмену.
    M.week_replies[20] = [reply(exam), reply(), reply()]
    j.run("custom", "2027-01-11", "2027-01-24")
    check("подтверждённая пустая опубликованная неделя сохраняется, неподтверждённая сохраняет старые пары",
          (date(2027, 1, 11) in j.checked_weeks and date(2027, 1, 18) not in j.checked_weeks)
          and sched.load_merged(j.root, j.group) == confirmed)

    def source(action, **fields):
        return call("/api/schedule/source", {"action": action, **fields})

    def available():
        return call("/api/schedule")

    address = M.url + "/custom/{group}/{date}"
    check("неподходящий адрес отклоняется", not source("save", name="Неверный", url="file:///schedule.html")["ok"])
    check("личное расписание принимает только адрес своего сайта",
          not source("save", id="timetable", name="Личное", url=M.url)["ok"])
    check("можно добавить свой источник", source("save", name="Лаборатория", url=address)["ok"])
    state = available()
    custom = next((key for key, title in state["short"].items() if title == "Лаборатория"), "")
    check("свой источник автоматически включён и сохранён на диске",
          custom in state["sources"] and APP.vault.load_settings()["schedule_custom_sources"][custom]["url"] == address)
    check("в ссылке своего источника подставлены группа и дата",
          state["sites"][custom].startswith(M.url + "/custom/ib-b-25-2-o/") and "{" not in state["sites"][custom])
    start = call("/api/schedule/save", {"schedule_sources": [custom], "start": True, "range": "custom",
                                        "from": "2027-01-18", "to": "2027-01-24"})
    result = wait_idle()
    merged = json.loads((j.root / "schedule.json").read_text(encoding="utf-8"))
    check("свой источник скачивает пары и добавляет их в офлайн-расписание",
          start["ok"] and result["ok"] and any(p["src"] == [custom] for p in merged["lessons"]))
    check("правка имени сохраняется с тем же идентификатором",
          source("save", id=custom, name="Моя лаборатория", url=address)["ok"] and available()["short"][custom] == "Моя лаборатория")
    check("правка адреса сохраняется и отражается в ссылке",
          source("save", id=custom, name="Моя лаборатория", url=address + "?new=1")["ok"]
          and available()["sites"][custom].endswith("?new=1"))
    check("удаление убирает пользовательский и стандартный источники",
          source("delete", id=custom)["ok"] and source("delete", id="excel")["ok"]
          and not {custom, "excel"}.intersection(available()["urls"]))
    merged = json.loads((j.root / "schedule.json").read_text(encoding="utf-8"))
    check("удалённый источник больше не виден в офлайн-расписании",
          custom not in merged["meta"]["sites"] and all(custom not in p["src"] for p in merged["lessons"]))
    check("при пустом выборе загрузка не включается сама",
          available()["sources"] == [] and not call("/api/schedule/save", {"start": True})["ok"])
    check("можно изменить адрес и название стандартного источника",
          source("save", id="schedule", name="Группа", url=address)["ok"]
          and available()["short"]["schedule"] == "Группа" and available()["urls"]["schedule"] == address)
    source("save", name="Лаборатория", url=address)
    check("сброс восстанавливает адреса, названия, список и стандартный выбор",
          source("reset")["ok"] and available()["order"] == sched.SOURCE_ORDER
          and available()["urls"]["schedule"] == sched.SOURCES["schedule"]["url"]
          and available()["short"]["schedule"] == sched.SOURCES["schedule"]["short"]
          and available()["sources"] == sched.DEFAULT_SOURCES
          and not set(sched.SOURCE_SETTINGS).intersection(APP.vault.load_settings()))
    check("ручной вход требует логин и пароль",
          not call("/api/schedule/personal", {"username": "student", "password": ""})["ok"])
    secret_before = APP.vault.load_secret()
    with stub.object(sched, "ScheduleJob") as factory:
        fake = factory.return_value
        fake.errors = {}
        fake.excel_out = None
        fake.cookies_out = [{"name": "temporary"}]
        fake.run.return_value = {"range": ["2027-01-11", "2027-01-17"], "total": 475, "per_source": {"timetable": 3}}
        started = call("/api/schedule/personal", {"username": " student ", "password": "test-only",
                                                 "range": "custom", "from": "2027-01-11", "to": "2027-01-17"})
        result = wait_idle()
        args, kwargs = factory.call_args
        check("ручной вход обновляет только личное расписание за выбранный период",
              started["ok"] and result["ok"] and "3 пар" in result["text"] and args[2] == ["timetable"]
              and kwargs["creds"] == ("student", "test-only") and kwargs["cookies"] == []
              and fake.run.call_args.args == ("custom", "2027-01-11", "2027-01-17"))
    check("учётные данные ручного входа не сохраняются", APP.vault.load_secret() == secret_before)
finally:
    M.stop()
print("FAILS:", FAILS); sys.exit(1 if FAILS else 0)
