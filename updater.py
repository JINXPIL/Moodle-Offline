"""Проверка обновлений самой программы. Только `requests` и стандартная библиотека; без Moodle-кода.

Что делает: раз в сутки (или по кнопке) спрашивает у GitHub, какая версия последняя, и сравнивает со своей.
Ходит ТОЛЬКО на api.github.com (последний релиз репозитория программы; через системный прокси, если он есть). Ничего о вас не отправляет:
ни пароля, ни имени, ни курсов — обычный запрос «какая версия последняя». GitHub видит только IP-адрес.
Собранная программа Windows (.exe) и Linux (один файл) может обновить себя сама, но только по нажатию кнопки «Обновить сейчас»:
скачивает свежий файл с github.com/JINXPIL/Moodle-Offline, сверяет контрольную сумму SHA-256 из того же релиза, проверяет, что это
программа (MZ / ELF), подменяет им себя и перезапускается.
Сборка Android скачивает и проверяет APK, затем открывает системный установщик по кнопке. macOS, Termux и исходники обновляются вручную.
Ссылки берутся только с github.com/JINXPIL/Moodle-Offline — любые другие из ответа выбрасываются.
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import sys
import threading
import time

REPO = "JINXPIL/Moodle-Offline"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
PAGE_URL = f"https://github.com/{REPO}/releases/latest"
SAFE_PREFIX = f"https://github.com/{REPO}/"

EVERY_HOURS = (6, 12, 24, 72, 168)         # как часто проверять само, часов
DEFAULT_EVERY = 24
RETRY_AFTER = 3600                          # не вышло (нет сети) — повторить через час, а не ждать сутки
ASSETS = {"exe": "MoodleOffline.exe", "apk": "MoodleOffline.apk"}      # Linux и macOS — по архитектуре, см. asset_for
CAN_SWAP = ("exe", "linux")      # эти сборки программа заменяет сама; macOS — приложение-папка, его меняют вручную
MAGIC = {"exe": b"MZ", "linux": b"\x7fELF", "apk": b"PK\x03\x04"}       # с чего начинается настоящая программа (чтобы не поставить чужой файл)
DL_HOSTS = ("github.com", "githubusercontent.com")   # куда может вести перенаправление при скачивании файла релиза
SWAP_LOCK = threading.Lock()
MAX_DL = 300 * 1024 * 1024                          # файл больше — это не наша программа


class UpdateError(Exception):
    pass


# ── версии ───────────────────────────────────────────────────────────────────
def parse_version(s) -> tuple | None:
    """'v1.12.1' → (1, 12, 1); '1.13.0-beta' → (1, 13, 0); мусор → None."""
    m = re.match(r"\s*[vV]?(\d+(?:\.\d+)*)", str(s or ""))
    return tuple(int(x) for x in m.group(1).split(".")) if m else None


def is_newer(latest, current) -> bool:
    a, b = parse_version(latest), parse_version(current)
    if not a or not b:
        return False
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


# ── где запущена программа ───────────────────────────────────────────────────
def this_system() -> str:
    return "windows" if os.name == "nt" else "macos" if sys.platform == "darwin" else "linux"


def kind(frozen: bool = False, apk: bool = False, android: bool = False, system: str | None = None) -> str:
    """apk — приложение для Android; termux — Termux; exe / linux / macos — собранная программа для этой системы;
    source — из исходников."""
    if apk:
        return "apk"
    if android:
        return "termux"
    if not frozen:
        return "source"
    return {"linux": "linux", "macos": "macos"}.get(system or this_system(), "exe")


def arch_name(machine: str | None = None) -> str:
    m = (machine or platform.machine() or "").lower()
    return {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64", "arm64e": "arm64"}.get(m, m)


def asset_for(k: str, machine: str | None = None) -> str:
    """Имя файла релиза для этой сборки: у Windows и Android одно, у Linux и macOS — по архитектуре процессора."""
    if k == "linux":
        return f"MoodleOffline-linux-{arch_name(machine)}"
    if k == "macos":
        return f"MoodleOffline-macos-{arch_name(machine)}.zip"
    return ASSETS.get(k, "")


def how_to(k: str, has_asset: bool = True) -> str:
    """Короткая подсказка, как обновиться именно здесь."""
    if k == "apk":
        return ("Нажмите «Обновить сейчас», чтобы скачать и проверить APK. Затем нажмите «Установить обновление» "
                "и подтвердите его в Android. При ручном скачивании откройте APK из загрузок браузера.")
    if k == "exe":
        return ("Нажмите «Обновить сейчас», чтобы скачать и проверить новую версию. Затем нажмите «Перезапустить и обновить». "
                "Вход, настройки и данные лежат в папке пользователя и сохранятся. "
                "Если делаете вручную («Скачать файл»): запускайте именно новый файл (в имени может быть «(1)»), "
                "старую копию программы закрывать не обязательно — новая сама попросит её закрыться.")
    if k == "linux":
        return ("Нажмите «Обновить сейчас»: программа сама скачает новую версию, проверит файл и перезапустится. "
                "Вход, настройки и данные лежат в вашей домашней папке и сохранятся. Если делаете вручную («Скачать файл»): "
                "замените старый файл новым и сделайте его исполняемым — chmod +x.")
    if k == "macos":
        return ("Нажмите «Скачать»: придёт архив MoodleOffline-macos-….zip. Закройте программу, распакуйте архив и перетащите "
                "MoodleOffline.app в «Программы» с заменой. Если macOS не даёт открыть новую копию — «Системные настройки» → «Конфиденциальность и безопасность» → «Всё равно открыть» (или в Терминале: xattr -dr com.apple.quarantine /Applications/MoodleOffline.app). "
                "Вход, настройки и данные лежат в ~/Library/Application Support/MoodleOffline и сохранятся.")
    if k == "termux":
        return ("В Termux выполните: cd ~/moodle-offline && git pull — и запустите программу заново. "
                "Если вы ставили приложение .apk, обновляйтесь им.")
    return "В папке программы выполните: git pull (или скачайте свежий архив с GitHub) и запустите заново."


# ── настройки ────────────────────────────────────────────────────────────────
def normalize(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    try:
        every = int(raw.get("every", DEFAULT_EVERY))
    except (TypeError, ValueError):
        every = DEFAULT_EVERY
    if every not in EVERY_HOURS:
        every = DEFAULT_EVERY
    try:
        last = float(raw.get("last_check") or 0)
    except (TypeError, ValueError):
        last = 0.0
    latest = raw.get("latest") if isinstance(raw.get("latest"), dict) else None
    return {"auto": bool(raw.get("auto", True)), "every": every, "last_check": last,
            "skip": str(raw.get("skip") or ""), "notified": str(raw.get("notified") or ""),
            "latest": latest, "error": str(raw.get("error") or "")}


def due(cfg: dict, now: float | None = None) -> bool:
    """Пора ли проверять само. Выключено — никогда."""
    now = time.time() if now is None else now
    if not cfg.get("auto"):
        return False
    last = float(cfg.get("last_check") or 0)
    if last > now + 60:                       # часы переводили назад — не ждём «в будущее»
        return True
    return now - last >= cfg.get("every", DEFAULT_EVERY) * 3600


# ── запрос к GitHub и разбор ответа ──────────────────────────────────────────
def safe_url(u) -> str:
    u = str(u or "")
    return u if u.startswith(SAFE_PREFIX) else ""


def summarize(release: dict, k: str, machine: str | None = None) -> dict:
    """Из ответа GitHub — только нужное (версия, ссылки, описание)."""
    if not isinstance(release, dict) or not parse_version(release.get("tag_name")):
        raise UpdateError("GitHub вернул непонятный ответ")
    want = asset_for(k, machine)
    asset = {}
    for a in release.get("assets") or []:
        if isinstance(a, dict) and want and str(a.get("name", "")).lower() == want.lower():
            asset = a
            break
    url = safe_url(asset.get("browser_download_url"))
    sha_url = ""
    for a in release.get("assets") or []:       # контрольная сумма лежит рядом: «MoodleOffline.exe.sha256»
        if isinstance(a, dict) and want and str(a.get("name", "")).lower() == want.lower() + ".sha256":
            sha_url = safe_url(a.get("browser_download_url"))
            break
    notes = str(release.get("body") or "").strip()
    return {"tag": str(release.get("tag_name")), "version": ".".join(map(str, parse_version(release["tag_name"]))),
            "page": safe_url(release.get("html_url")) or PAGE_URL,
            "asset_name": asset.get("name", "") if url else "", "asset_url": url, "sha_url": sha_url if url else "",
            "size": int(asset.get("size") or 0) if url else 0,
            "published": str(release.get("published_at") or "")[:10],
            "notes": notes[:700] + ("…" if len(notes) > 700 else "")}


def _reason(e: Exception) -> str:
    """Короткая причина сбоя связи простыми словами — чтобы было видно, что чинить."""
    import requests
    if isinstance(e, requests.exceptions.SSLError):
        return "ошибка защищённого соединения (проверьте дату и время на компьютере, антивирус, прокси)"
    if isinstance(e, requests.exceptions.ProxyError):
        return "не работает прокси"
    if isinstance(e, requests.exceptions.ConnectTimeout) or isinstance(e, requests.exceptions.ReadTimeout):
        return "GitHub не ответил вовремя (возможно, он у вас не открывается без VPN/прокси)"
    if isinstance(e, requests.exceptions.ConnectionError):
        t = str(e).lower()
        if "name or service" in t or "getaddrinfo" in t or "resolve" in t:
            return "не нашёл адрес api.github.com (DNS или нет интернета)"
        return "не удалось соединиться с api.github.com (нет интернета или он заблокирован)"
    return type(e).__name__


def fetch_latest(current: str, use_system_proxy: bool = True, url: str | None = None, timeout: int = 15) -> dict:
    """Один запрос «последний релиз». → ответ GitHub (dict). Ошибки — UpdateError с понятным текстом.
    GitHub — не сайт вуза, поэтому системный прокси/VPN используем (на Windows берётся из настроек системы);
    если через прокси не вышло — один раз пробуем напрямую."""
    import requests
    url = url or API_URL                      # адрес подменяют только тесты
    hdr = {"Accept": "application/vnd.github+json", "User-Agent": f"MoodleOffline/{current}"}
    r, err = None, None
    for env in ((True, False) if use_system_proxy else (False,)):
        s = requests.Session()
        s.trust_env = env
        try:
            r = s.get(url, timeout=timeout, headers=hdr)
            break
        except requests.RequestException as e:
            err = e
        finally:
            s.close()
    if r is None:
        raise UpdateError("нет связи с GitHub: " + _reason(err)) from None
    if r.status_code == 404:
        raise UpdateError("на GitHub пока нет ни одного выпущенного релиза")
    if r.status_code in (403, 429):
        raise UpdateError("GitHub временно не отвечает (слишком много запросов) — попробуйте позже")
    if r.status_code != 200:
        raise UpdateError(f"GitHub ответил кодом {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise UpdateError("GitHub вернул непонятный ответ") from None


def run_check(cfg: dict, current: str, k: str, now: float | None = None, fetch=None) -> dict:
    """Проверка: обновляет `cfg` (когда проверяли, что нашли или какая ошибка). → тот же `cfg`.
    `fetch(current)` можно подменить в тестах."""
    now = time.time() if now is None else now
    try:
        rel = (fetch or fetch_latest)(current)
        cfg["latest"] = summarize(rel, k)
        cfg["error"] = ""
        cfg["last_check"] = now
    except UpdateError as e:
        cfg["error"] = str(e)
        # нет связи — повторим через час, а не через сутки
        cfg["last_check"] = now - max(0, cfg.get("every", DEFAULT_EVERY) * 3600 - RETRY_AFTER)
    return cfg


def status(cfg: dict, current: str, k: str) -> dict:
    """Всё, что нужно окну: версия, что найдено, новее ли, как обновиться."""
    lt = cfg.get("latest") or None
    newer = bool(lt and is_newer(lt.get("version"), current))
    return {"current": current, "kind": k, "auto": bool(cfg.get("auto")), "every": cfg.get("every", DEFAULT_EVERY),
            "every_options": list(EVERY_HOURS), "last_check": cfg.get("last_check", 0) or 0,
            "error": cfg.get("error", ""), "latest": lt, "newer": newer,
            "skipped": bool(newer and lt and cfg.get("skip") == lt.get("tag")),
            "how": how_to(k, bool(lt and lt.get("asset_url")))}


# ── обновление .exe прямо из программы ───────────────────────────────────────
def host_ok(url) -> bool:
    """Скачивать можно только с GitHub (и его хранилища файлов релизов), только по https."""
    from urllib.parse import urlparse
    u = urlparse(str(url or ""))
    h = (u.hostname or "").lower()
    return u.scheme == "https" and any(h == d or h.endswith("." + d) for d in DL_HOSTS)


def parse_sha256(text) -> str:
    """'abc…  MoodleOffline.exe' → 'abc…' (64 шестнадцатеричных знака) или ''."""
    m = re.match(r"\s*([0-9a-fA-F]{64})(?:\s|$)", str(text or ""))
    return m.group(1).lower() if m else ""


def part_path(exe) -> str:
    return str(exe) + ".part"


def new_path(exe) -> str:
    return str(exe) + ".new"


def old_path(exe) -> str:
    return str(exe) + ".old"


def can_write_next_to(exe) -> bool:
    """Можно ли класть файлы рядом с программой (в «Program Files» обычно нельзя — тогда обновляем вручную)."""
    d = os.path.dirname(os.path.abspath(str(exe))) or "."
    probe = os.path.join(d, f".mo_write_test_{os.getpid()}")
    try:
        with open(probe, "wb") as f:
            f.write(b"x")
        os.remove(probe)
        return True
    except OSError:
        return False


def _get(url: str, use_system_proxy: bool, timeout: int, stream: bool, current: str):
    """GET с той же логикой прокси, что у проверки версии. → ответ (его закрывает вызывающий)."""
    import requests
    hdr = {"User-Agent": f"MoodleOffline/{current}", "Accept": "application/octet-stream"}
    err = None
    for env in ((True, False) if use_system_proxy else (False,)):
        s = requests.Session()
        s.trust_env = env
        try:
            r = s.get(url, timeout=timeout, headers=hdr, stream=stream)
            r._mo_session = s
            return r
        except requests.RequestException as e:
            err = e
            s.close()
    raise UpdateError("нет связи с GitHub: " + _reason(err)) from None


def fetch_expected_sha(sha_url: str, current: str = "", use_system_proxy: bool = True) -> str:
    if not sha_url or not safe_url(sha_url):
        raise UpdateError("в релизе нет контрольной суммы — обновите вручную")
    r = _get(sha_url, use_system_proxy, 20, False, current)
    try:
        if not all(host_ok(x.url) for x in list(r.history) + [r]) or r.status_code != 200:
            raise UpdateError("не удалось получить контрольную сумму файла")
        sha = parse_sha256(r.text[:400])
    finally:
        r._mo_session.close()
    if not sha:
        raise UpdateError("контрольная сумма в релизе записана непонятно — обновите вручную")
    return sha


def download_verified(url: str, dest, expected_sha: str, size_hint: int = 0, progress=None, stop=None,
                      current: str = "", use_system_proxy: bool = True, magic: bytes = b"MZ") -> str:
    """Скачать файл релиза в dest, сверить SHA-256 и размер. → путь. Любая проблема — UpdateError, недокачанное удаляется.
    progress(done, total) вызывается по ходу; stop() → True прерывает."""
    if not safe_url(url):
        raise UpdateError("адрес файла не с GitHub программы — отказываюсь качать")
    dest = str(dest)
    part = dest + ".part"
    r = _get(url, use_system_proxy, 30, True, current)
    try:
        if not all(host_ok(x.url) for x in list(r.history) + [r]):
            raise UpdateError("GitHub перенаправил на неожиданный адрес — отказываюсь качать")
        if r.status_code != 200:
            raise UpdateError(f"GitHub ответил кодом {r.status_code}")
        total = int(r.headers.get("Content-Length") or size_hint or 0)
        if total > MAX_DL or (size_hint and total and abs(total - size_hint) > max(1024, size_hint // 20)):
            raise UpdateError("размер файла не совпадает с описанием релиза")
        h = hashlib.sha256()
        done = 0
        try:
            with open(part, "wb") as f:
                for chunk in r.iter_content(256 * 1024):
                    if stop and stop():
                        raise UpdateError("скачивание остановлено")
                    if not chunk:
                        continue
                    done += len(chunk)
                    if done > MAX_DL:
                        raise UpdateError("файл слишком большой")
                    f.write(chunk)
                    h.update(chunk)
                    if progress:
                        progress(done, total)
        except OSError as e:
            raise UpdateError(f"не удалось записать файл: {e.strerror or e}") from None
        except Exception as e:
            if isinstance(e, UpdateError):
                raise
            import requests
            if isinstance(e, requests.RequestException):
                raise UpdateError("связь оборвалась при скачивании — попробуйте ещё раз") from None
            raise
        if total and done != total:
            raise UpdateError("файл скачался не полностью — попробуйте ещё раз")
        if h.hexdigest() != expected_sha.lower():
            raise UpdateError("контрольная сумма скачанного файла не совпала — файл не используем")
        with open(part, "rb") as f:
            if f.read(len(magic)) != magic:
                raise UpdateError("скачанный файл не похож на программу для этой системы")
        os.replace(part, dest)
        return dest
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    finally:
        r.close()
        r._mo_session.close()


def swap_exe(exe, new) -> None:
    """Подменить работающую программу новым файлом. Windows не даёт перезаписать запущенный .exe, но даёт его переименовать:
    прежний уходит в «….exe.old», новый встаёт на его место. Не вышло — всё возвращается как было."""
    with SWAP_LOCK:
        _swap_exe(str(exe), str(new))


def _swap_exe(exe: str, new: str) -> None:
    old = old_path(exe)

    if os.name != "nt":                    # скачанный файл не исполняемый: без этого новая копия не запустится
        try:
            os.chmod(new, 0o755)
        except OSError as e:
            raise UpdateError(f"не удалось дать новому файлу право на запуск: {e.strerror or e}") from None
    try:
        os.replace(exe, old)
    except FileNotFoundError:
        if os.name == "nt" and not os.path.exists(exe):
            try:
                os.rename(new, exe)
            except OSError as e:
                raise UpdateError(f"не удалось восстановить программу по прежнему адресу: {e.strerror or e}") from None
            return
        raise UpdateError("файл программы исчез во время обновления — скачайте новую версию вручную") from None
    except OSError as e:
        raise UpdateError(f"не удалось переименовать программу: {e.strerror or e}") from None
    try:
        os.replace(new, exe)
    except OSError as e:
        try:
            os.replace(old, exe)           # возвращаем прежнюю
        except OSError:
            pass
        raise UpdateError(f"не удалось поставить новый файл: {e.strerror or e}") from None


def launch(exe) -> None:
    """Запустить программу заново как отдельный процесс (после обновления). Подробности — в `launch_cmd`."""
    try:
        launch_cmd([str(exe)], cwd=os.path.dirname(os.path.abspath(str(exe))) or None)
    except UpdateError as e:
        raise UpdateError(f"новая версия установлена, но не запустилась: {e}. Откройте программу сами.") from None


def launch_cmd(cmd, cwd=None, extra_env=None) -> None:
    """Запустить `cmd` отдельным процессом, который переживёт эту копию (Windows: без консоли и вне её группы).
    У собранного PyInstaller'ом exe нужно сбросить окружение (PYINSTALLER_RESET_ENVIRONMENT), иначе новая копия возьмёт
    временную папку этой, которая исчезнет при её закрытии. `extra_env` — добавки к окружению (например, признак перезапуска)."""
    env = dict(os.environ)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    for k in ("_MEIPASS2", "_PYI_APPLICATION_HOME_DIR", "_PYI_ARCHIVE_FILE", "_PYI_PARENT_PROCESS_LEVEL"):
        env.pop(k, None)
    env.update(extra_env or {})
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0x8) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
    try:
        subprocess.Popen([str(c) for c in cmd], env=env, close_fds=True, creationflags=flags, cwd=cwd,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        raise UpdateError(f"не запустилась: {e.strerror or e}") from None


def cleanup(exe) -> bool:
    """Убрать остатки обновления рядом с программой (прежняя копия, недокачанное). Занятое пока не трогаем.
    → True, если ничего не осталось."""
    left = False
    paths = [new_path(exe), part_path(exe), str(exe) + ".new.part"]
    if os.path.isfile(exe):
        paths.append(old_path(exe))
    for p in paths:
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            left = True
    return not left


def cleanup_later(exe, tries: int = 40, pause: float = 2.0, sleep=time.sleep):
    """Убрать остатки запуска и при необходимости повторить удаление только прежней копии.
    Скачанные после запуска .new и .part фоновый поток не трогает. → поток (для тестов)."""
    cleanup(exe)                         # .new и .part убираем только до запуска сервера
    old = old_path(exe)
    try:
        previous = os.stat(old)
    except OSError:
        previous = None

    def run():
        if previous is None:
            return
        for _ in range(tries):
            try:
                with SWAP_LOCK:
                    if not os.path.isfile(exe) or not os.path.samestat(previous, os.stat(old)):
                        return
                    os.remove(old)
                    return
            except FileNotFoundError:
                return
            except OSError:
                sleep(pause)
    th = threading.Thread(target=run, daemon=True, name="update-cleanup")
    th.start()
    return th


def should_notify(cfg: dict, st: dict) -> bool:
    """Сообщить о новой версии один раз на каждую версию; «пропущенную» — не сообщать."""
    lt = st.get("latest") or {}
    return bool(st.get("newer") and not st.get("skipped") and lt.get("tag") and cfg.get("notified") != lt.get("tag"))


def notice_text(st: dict) -> str:
    lt = st.get("latest") or {}
    return f"Вышла новая версия {lt.get('version', '')} (у вас {st.get('current', '')}). Откройте «Настройки» → «Обновление программы»."
