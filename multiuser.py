"""Cấu hình người dùng và hàng đợi bền vững cho một tiến trình Telegram."""

import json
import os
import re
import sqlite3
import time
from pathlib import Path
from threading import Condition


def instagram_names(text):
    names = [line.strip().removeprefix("@").lower() for line in text.splitlines() if line.strip()]
    if not names or len(names) > 500 or any(not re.fullmatch(r"[a-z0-9._]{1,30}", name) for name in names):
        raise ValueError("Danh sách cần từ 1 đến 500 dòng, mỗi dòng chỉ gồm một tên Instagram.")
    return list(dict.fromkeys(names))


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("File cấu hình có trường hoặc Telegram ID trùng.")
    return fields


def load_users(path):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or not data:
        raise ValueError("Cấu hình người dùng phải là bảng Telegram ID.")
    users = {}
    tokens = set()
    for user_id, profile in data.items():
        if not re.fullmatch(r"[1-9][0-9]{0,15}", user_id) or not isinstance(profile, dict):
            raise ValueError("Hồ sơ Telegram không hợp lệ.")
        token = profile.get("pr_social_api_token")
        key = profile.get("webkey_license_key")
        if not isinstance(token, str) or not re.fullmatch(r"prsa_[A-Za-z0-9_-]+", token.strip()):
            raise ValueError("Mỗi hồ sơ cần token PR.SOCIAL hợp lệ.")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Z0-9-]{4,64}", key.strip().upper()):
            raise ValueError("Mỗi hồ sơ cần key WebKey hợp lệ.")
        token = token.strip()
        if token in tokens:
            raise ValueError("Hai Telegram ID đang dùng chung token PR.SOCIAL.")
        tokens.add(token)
        users[int(user_id)] = (token, key.strip())
    return users


class UpdateQueue:
    def __init__(self, path):
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            PRAGMA secure_delete = ON;
            CREATE TABLE IF NOT EXISTS pending (
                update_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                message TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS telegram_offset (
                id INTEGER PRIMARY KEY, next_id INTEGER NOT NULL, received_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS profiles (
                user_id INTEGER PRIMARY KEY, api_token TEXT NOT NULL UNIQUE, webkey TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blocked_users (user_id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS instagram_queue (user_id INTEGER PRIMARY KEY, state TEXT NOT NULL);
        """)
        self.condition = Condition()
        self.running_users = set()
        self.activations = {}
        self.stopping = False

    def profiles(self):
        with self.condition:
            return {user_id: (token, key) for user_id, token, key in
                    self.db.execute("SELECT user_id, api_token, webkey FROM profiles")}

    def token_available(self, user_id, token):
        with self.condition:
            return self.db.execute("SELECT 1 FROM profiles WHERE api_token = ? AND user_id <> ?",
                                   (token, user_id)).fetchone() is None

    def save_profile(self, user_id, token, key):
        with self.condition, self.db:
            if self.is_blocked(user_id):
                return False
            self.db.execute("""INSERT INTO profiles VALUES (?, ?, ?)
                               ON CONFLICT(user_id) DO UPDATE SET api_token = excluded.api_token,
                               webkey = excluded.webkey""", (user_id, token, key))
            return True

    def delete_profile(self, user_id):
        with self.condition, self.db:
            self.db.execute("DELETE FROM profiles WHERE user_id = ?", (user_id,))
            self.db.execute("DELETE FROM instagram_queue WHERE user_id = ?", (user_id,))

    def instagram_queue(self, user_id):
        with self.condition:
            row = self.db.execute("SELECT state FROM instagram_queue WHERE user_id = ?", (user_id,)).fetchone()
        return json.loads(row[0]) if row else {"accounts": [], "quota": 1, "issued": 0, "mode": "mixed",
                                                "next_action": "like", "assignment": None}

    def save_instagram_queue(self, user_id, state):
        with self.condition, self.db:
            self.db.execute("INSERT OR REPLACE INTO instagram_queue VALUES (?, ?)", (user_id, json.dumps(state)))

    def is_blocked(self, user_id):
        with self.condition:
            return self.db.execute("SELECT 1 FROM blocked_users WHERE user_id = ?", (user_id,)).fetchone() is not None

    def blocked_users(self):
        with self.condition:
            return {user_id for (user_id,) in self.db.execute("SELECT user_id FROM blocked_users")}

    def set_blocked(self, user_id, blocked):
        with self.condition, self.db:
            if blocked:
                self.db.execute("INSERT OR IGNORE INTO blocked_users VALUES (?)", (user_id,))
            else:
                self.db.execute("DELETE FROM blocked_users WHERE user_id = ?", (user_id,))

    def offset(self):
        with self.condition:
            saved = self.db.execute("SELECT next_id, received_at FROM telegram_offset WHERE id = 1").fetchone()
            # Telegram can choose a new update ID after a week without updates.
            return saved[0] if saved and time.time() - saved[1] < 6 * 86400 else 0

    def limit(self):
        with self.condition:
            return min(100, max(0, 400 - self.db.execute("SELECT COUNT(*) FROM pending").fetchone()[0]))

    def add(self, updates, users, self_service=False, admin_id=None):
        if not updates:
            return
        with self.condition, self.db:
            for update in updates:
                message = update.get("message", {})
                callback = update.get("callback_query")
                if callback:
                    source = callback.get("message", {})
                    chat = source.get("chat", {})
                    sender = callback.get("from", {})
                    data = callback.get("data", "")
                    is_admin_callback = data.startswith("admin:")
                    if (chat.get("type") != "private" or sender.get("id") is None or chat.get("id") != sender["id"]
                            or not (data.startswith("menu:") or (is_admin_callback and sender["id"] == admin_id))):
                        continue
                    message = {"chat": chat, "from": sender, "text": "/admin" if is_admin_callback else "/menu"}
                chat = message.get("chat", {})
                user_id = message.get("from", {}).get("id")
                if chat.get("type") != "private" or user_id is None or chat.get("id") != user_id:
                    continue
                text = message.get("text", "").strip()
                document = message.get("document", {})
                file_id = document.get("file_id") if document.get("file_name", "").lower().endswith(".txt") else None
                looks_like_names = (
                    (re.fullmatch(r"@?[a-zA-Z0-9._]{1,30}", text) and not text.isdecimal())
                    or "\n" in text or re.match(r"@?[a-zA-Z0-9._]{1,30}\|", text)
                )
                if file_id or (user_id in users and not text.startswith("/") and looks_like_names):
                    text = f"/ig_add {text}"
                parts = text.split(maxsplit=1)
                if not parts or not parts[0].startswith("/"):
                    continue
                command = parts[0].split("@", 1)[0].lower()
                if not self_service and user_id not in users and command != "/id" and user_id != admin_id:
                    continue
                activation = command == "/activate"
                if activation and not self_service:
                    continue
                command_message = {"chat": {"type": "private", "id": user_id},
                                   "from": {"id": user_id}, "text": text}
                if activation:
                    command_message["text"] = "/activate"
                    command_message["message_id"] = message.get("message_id")
                if command == "/ig_add":
                    command_message["text"] = "/ig_add"
                    if file_id:
                        command_message["ig_file"] = file_id
                    else:
                        try:
                            command_message["ig_names"] = instagram_names(parts[1] if len(parts) > 1 else "")
                        except ValueError:
                            command_message["ig_names"] = []
                if callback:
                    field = "admin_callback" if is_admin_callback else "menu_callback"
                    command_message[field] = {"id": callback["id"], "data": data, "message_id": source["message_id"]}
                inserted = self.db.execute("INSERT OR IGNORE INTO pending VALUES (?, ?, ?)",
                                           (update["update_id"], user_id, json.dumps(command_message)))
                if activation and inserted.rowcount:
                    self.activations[update["update_id"]] = parts[1] if len(parts) == 2 else ""
            self.db.execute("INSERT OR REPLACE INTO telegram_offset VALUES (1, ?, ?)",
                            (max(item["update_id"] for item in updates) + 1, int(time.time())))
            self.condition.notify_all()

    def take(self):
        with self.condition:
            while not self.stopping:
                rows = self.db.execute("SELECT update_id, user_id, message FROM pending ORDER BY update_id")
                for update_id, user_id, message in rows:
                    if user_id not in self.running_users:
                        self.running_users.add(user_id)
                        message = json.loads(message)
                        if update_id in self.activations:
                            message["activation"] = self.activations.pop(update_id)
                        return update_id, user_id, message
                self.condition.wait()
        return None

    def finish(self, update_id, user_id):
        with self.condition, self.db:
            self.db.execute("DELETE FROM pending WHERE update_id = ?", (update_id,))
            self.running_users.remove(user_id)
            self.condition.notify_all()

    def stop(self):
        with self.condition:
            self.stopping = True
            self.condition.notify_all()

    def close(self):
        self.db.close()
