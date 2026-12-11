"""Local account registry. Each account uses its own Vault and download folder."""
import json
import re
import shutil
import stat
import uuid
from pathlib import Path

import moodle_offline as mo


class Accounts:
    LEGACY = "default"
    PROFILE_FILES = (
        "settings.json", "settings.json.bak", "settings.json.before-reset", "session.bin",
        "notify.bin", "ai.bin", "mcp.bin", "offline.json", "ui_state.json", "watch.json",
        "watch.lock", "login_debug.txt", "lk_debug.txt", "iot_debug.txt", "electives_debug.txt",
        "incoming_transfer.zip", "covers", "structure", "reader", "notes_trash",
    )
    OUTPUT_NAMES = (
        mo.GRADES_FILE, mo.NEWS_FILE, mo.LOG_FILE, mo.NEW_FILE, mo.FAILED_FILE, mo.RULES_FILE,
        mo.BACKUP_DIR, ".moodle_deadlines.json", ".moodle_search.sqlite", ".moodle_search.sqlite-wal",
        ".moodle_search.sqlite-shm", "_debug", "Календарь", "Расписание", "Успеваемость",
        "Заметки", "Элективы", "снимки", "Перенос",
    )

    def __init__(self, root: Path, default_out: Path):
        self.root, self.default_out = root, default_out
        self.path = root / "accounts.json"
        self.purging = None
        try:
            self.data = json.loads(mo.read_text_retry(self.path))
        except FileNotFoundError:
            self.data = {"active": self.LEGACY, "ids": [self.LEGACY], "retired": []}
        ids = self.data["ids"]
        if (not ids or self.data["active"] not in ids or
                any(i != self.LEGACY and not re.fullmatch(r"[0-9a-f]{32}", i) for i in ids)):
            raise ValueError("Неверный список аккаунтов")

    def directory(self, account):
        return self.root if account == self.LEGACY else self.root / "accounts" / account

    def output(self, account):
        return self.default_out if account == self.LEGACY else self.directory(account) / "Материалы"

    def listing(self):
        rows = []
        for account in self.data["ids"]:
            vault = mo.Vault(self.directory(account))
            st = vault.load_settings()
            secret = vault.load_secret()
            rows.append({"id": account, "username": st.get("username", ""),
                         "name": st.get("account_name", ""),
                         "url": st.get("base_url", mo.DEFAULT_URL),
                         "remember": st.get("remember", True),
                         "has_saved_login": vault.secret_path.is_file(),
                         "saved_login": "password" if secret.get("password") else "session" if secret.get("cookies") else ""})
        return {"active": self.data["active"], "accounts": rows}

    def save(self, active, ids, retired=None):
        data = {"active": active, "ids": ids, "retired": self.data.get("retired", []) if retired is None else retired}
        mo.write_text_atomic(self.path, json.dumps(data, ensure_ascii=False), durable=True)
        self.data = data

    def new_id(self):
        return uuid.uuid4().hex

    @staticmethod
    def _check_child(root, path):
        """Принадлежность проверяем до рекурсивного удаления, включая ссылки Windows."""
        if path.parent != root or path.resolve() != root / path.name:
            raise ValueError(f"Путь выходит за пределы папки аккаунта: {path}")
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Программа пропустила ссылку на другую папку или файл: {path}")
        return True

    def deletion_targets(self, account):
        """Только данные выбранного аккаунта. В общей папке берём известные файлы и каталоги программы."""
        root = self.root.resolve()
        profile = self.directory(account)
        if account == self.LEGACY:
            profile = root
            targets = [p for name in self.PROFILE_FILES if self._check_child(root, p := root / name)]
            targets += [p for p in sorted(root.glob("login_page_*.html")) if self._check_child(root, p)]
        else:
            parent = root / "accounts"
            self._check_child(root, parent)
            profile = parent / account
            targets = [profile] if self._check_child(parent, profile) else []
        settings = mo.Vault(profile).load_settings()
        folder = Path(settings.get("out_dir") or self.output(account)).expanduser().absolute()
        # macOS exposes system paths such as /var through aliases. Resolve the
        # parent first, then refuse a link at the selected directory itself.
        out = folder.parent.resolve() / folder.name if folder.name else folder
        if out != out.parent:
            self._check_child(out.parent, out)
        if self.overlaps(account, out):
            raise ValueError(f"Папка материалов используется другим аккаунтом: {out}")
        if account == self.LEGACY or not out.is_relative_to(profile):
            if out == out.parent or root.is_relative_to(out) or out.is_relative_to(root / "accounts"):
                raise ValueError(f"Выбрана общая папка программы: {out}")
            targets = self._external_targets(out) + targets
        for target in targets:
            if self.overlaps(account, target):
                raise ValueError(f"Эти данные используются другим аккаунтом: {target}")
        return list(dict.fromkeys(targets)), out

    def _external_targets(self, out):
        if not out.exists():
            return []
        state_path = out / mo.STATE_FILE
        known = set()
        if self._check_child(out, state_path):
            try:
                state = json.loads(mo.read_text_retry(state_path))
                known = {entry.get("dir") for entry in (state.get("courses") or {}).values()
                         if isinstance(entry, dict) and isinstance(entry.get("dir"), str)}
            except (ValueError, AttributeError):
                pass
        files = set(self.OUTPUT_NAMES)
        for path in out.iterdir():
            if path.name in known and path.is_dir():
                files.add(path.name)
            elif path.is_dir() and not path.is_symlink():
                marker = path / mo.COURSE_JSON
                if marker.is_file() and self._check_child(out, path):
                    files.add(path.name)
        targets = [path for name in sorted(files) if self._check_child(out, path := out / name)]
        if state_path.exists():  # Состояние удаляем последним, чтобы повторить очистку после ошибки.
            targets.append(state_path)
        return targets

    @staticmethod
    def delete_targets(targets):
        for path in targets:
            if Accounts._check_child(path.parent, path):
                if path.is_dir():
                    shutil.rmtree(mo.fsp(path))
                else:
                    mo.funlink(path)

    def find(self, base, username, user_id, *, exclude):
        for account in self.data["ids"]:
            if account == exclude:
                continue
            st = mo.Vault(self.directory(account)).load_settings()
            if mo.normalize_base(st.get("base_url")) == base and (
                    (user_id and st.get("account_user_id") == user_id)
                    or (username and str(st.get("username") or "").casefold() == username.casefold())):
                return account
        return None

    def overlaps(self, account, folder):
        path = Path(folder).expanduser().resolve()
        reserved = [Path(p) for p in self.data.get("retired", [])]
        for other in self.data["ids"]:
            if other == account:
                continue
            st = mo.Vault(self.directory(other)).load_settings()
            reserved += [Path(st.get("out_dir") or self.output(other)), self.directory(other)] if other != self.LEGACY else [
                Path(st.get("out_dir") or self.output(other))]
        return any(path.is_relative_to(p.resolve()) or p.resolve().is_relative_to(path) for p in reserved)
