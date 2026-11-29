"""Local account registry. Each account uses its own Vault and download folder."""
import json
import re
import uuid
from pathlib import Path

import moodle_offline as mo


class Accounts:
    LEGACY = "default"

    def __init__(self, root: Path, default_out: Path):
        self.root, self.default_out = root, default_out
        self.path = root / "accounts.json"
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
            st = mo.Vault(self.directory(account)).load_settings()
            rows.append({"id": account, "username": st.get("username", ""),
                         "name": st.get("account_name", ""),
                         "url": st.get("base_url", mo.DEFAULT_URL)})
        return {"active": self.data["active"], "accounts": rows}

    def save(self, active, ids, retired=None):
        data = {"active": active, "ids": ids, "retired": self.data.get("retired", []) if retired is None else retired}
        mo.write_text_atomic(self.path, json.dumps(data, ensure_ascii=False), durable=True)
        self.data = data

    def new_id(self):
        return uuid.uuid4().hex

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
