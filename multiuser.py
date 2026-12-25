"""Cấu hình người dùng và hàng đợi bền vững cho một tiến trình Telegram."""

import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Condition


from ig_engine import looks_like_proxy_batch, parse_cookie_header


IG_CREDENTIAL_WARNING = ("Không nhập cookie vào lệnh này. "
                         "Gửi username|cookie|proxy hoặc file .txt để bot tự thêm và xác minh.")


def has_instagram_cookie(text):
    return bool(re.search(r"(?<![a-z0-9_])(?:sessionid|csrftoken|ds_user_id)\s*=", text, re.I))


def instagram_names(text):
    if has_instagram_cookie(text):
        raise ValueError(IG_CREDENTIAL_WARNING)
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
            CREATE TABLE IF NOT EXISTS instagram_log_subscribers (user_id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS instagram_accounts (
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                cookie TEXT NOT NULL,
                proxy TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ok',
                last_error TEXT NOT NULL DEFAULT '',
                updated_at INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (user_id, username)
            );
            CREATE TABLE IF NOT EXISTS instagram_onboarding (
                user_id INTEGER NOT NULL, username TEXT NOT NULL, state TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '', next_check INTEGER,
                PRIMARY KEY (user_id, username)
            );
            CREATE INDEX IF NOT EXISTS instagram_onboarding_due ON instagram_onboarding(next_check);
            CREATE TABLE IF NOT EXISTS instagram_order_reports (
                user_id INTEGER NOT NULL, username TEXT NOT NULL, order_id INTEGER NOT NULL,
                operation TEXT NOT NULL, key_scope TEXT NOT NULL, expires INTEGER NOT NULL, next_check INTEGER NOT NULL,
                PRIMARY KEY (user_id, username)
            );
            INSERT OR IGNORE INTO instagram_onboarding (user_id, username, state, next_check)
                SELECT user_id, username, 'pending', 0 FROM instagram_accounts;
            INSERT OR IGNORE INTO instagram_onboarding (user_id, username, state, next_check)
                SELECT q.user_id, a.value, 'pending', 0
                FROM instagram_queue AS q, json_each(q.state, '$.accounts') AS a;
            CREATE TABLE IF NOT EXISTS deputy_admin (
                id INTEGER PRIMARY KEY CHECK (id = 1), admin_id INTEGER NOT NULL, user_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS broadcast_drafts (
                user_id INTEGER PRIMARY KEY, draft_id INTEGER NOT NULL, text TEXT NOT NULL
            );
        """)
        self.condition = Condition()
        self.running_users = set()
        self.running_instagram = set()
        self.activations = {}
        self.ig_payloads = {}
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
            previous = self.db.execute("SELECT api_token FROM profiles WHERE user_id = ?", (user_id,)).fetchone()
            self.db.execute("""INSERT INTO profiles VALUES (?, ?, ?)
                               ON CONFLICT(user_id) DO UPDATE SET api_token = excluded.api_token,
                                webkey = excluded.webkey""", (user_id, token, key))
            if previous and previous[0] != token:
                self.db.execute("""UPDATE instagram_onboarding SET state = 'pending', detail = '', next_check = 0
                                   WHERE user_id = ?""", (user_id,))
            return True

    def delete_profile(self, user_id):
        with self.condition, self.db:
            self.db.execute("DELETE FROM profiles WHERE user_id = ?", (user_id,))
            self.db.execute("DELETE FROM instagram_queue WHERE user_id = ?", (user_id,))
            self.db.execute("DELETE FROM instagram_accounts WHERE user_id = ?", (user_id,))
            self.db.execute("DELETE FROM instagram_onboarding WHERE user_id = ?", (user_id,))
            self.db.execute("DELETE FROM instagram_order_reports WHERE user_id = ?", (user_id,))
            self.db.execute("DELETE FROM instagram_log_subscribers WHERE user_id = ?", (user_id,))

    def shows_order_logs(self, user_id):
        with self.condition:
            return self.db.execute("SELECT 1 FROM instagram_log_subscribers WHERE user_id = ?",
                                   (user_id,)).fetchone() is not None

    def set_order_log_display(self, user_id, enabled):
        with self.condition, self.db:
            if enabled:
                self.db.execute("INSERT OR IGNORE INTO instagram_log_subscribers VALUES (?)", (user_id,))
            else:
                self.db.execute("DELETE FROM instagram_log_subscribers WHERE user_id = ?", (user_id,))

    def instagram_queue(self, user_id):
        with self.condition:
            row = self.db.execute("SELECT state FROM instagram_queue WHERE user_id = ?", (user_id,)).fetchone()
        state = json.loads(row[0]) if row else {}
        defaults = {"accounts": [], "quota": 1, "issued": 0, "mode": "mixed",
                    "next_action": "like", "assignment": None, "delay": 15}
        for key, value in defaults.items():
            state.setdefault(key, value)
        return state

    def save_instagram_queue(self, user_id, state):
        with self.condition, self.db:
            self.db.execute("INSERT OR REPLACE INTO instagram_queue VALUES (?, ?)", (user_id, json.dumps(state)))

    def save_instagram_accounts(self, user_id, items, *, enroll=None):
        now = int(time.time())
        with self.condition, self.db:
            if enroll is not None:
                state = self.instagram_queue(user_id)
                fresh = [name for name in enroll if name not in state["accounts"]]
                if len(state["accounts"]) + len(fresh) > 500:
                    raise ValueError("Hàng chờ chứa tối đa 500 tài khoản Instagram.")
                state["accounts"].extend(fresh)
                self.db.execute("INSERT OR REPLACE INTO instagram_queue VALUES (?, ?)", (user_id, json.dumps(state)))
                self.db.executemany(
                    """INSERT INTO instagram_onboarding (user_id, username, state, next_check)
                       VALUES (?, ?, 'pending', 0) ON CONFLICT(user_id, username) DO UPDATE
                       SET state = 'pending', detail = '', next_check = 0""",
                    [(user_id, name) for name in enroll],
                )
            for item in items:
                username = item["username"].strip().removeprefix("@").lower()
                cookie = item["cookie"].strip()
                proxy = item.get("proxy", "").strip()
                existing = self.db.execute(
                    "SELECT proxy FROM instagram_accounts WHERE user_id = ? AND username = ?",
                    (user_id, username),
                ).fetchone()
                if existing and not proxy:
                    proxy = existing[0] or ""
                self.db.execute(
                    """INSERT INTO instagram_accounts (user_id, username, cookie, proxy, status, last_error, updated_at)
                       VALUES (?, ?, ?, ?, 'ok', '', ?)
                       ON CONFLICT(user_id, username) DO UPDATE SET
                           cookie = excluded.cookie,
                           proxy = excluded.proxy,
                           status = 'ok',
                           last_error = '',
                           updated_at = excluded.updated_at""",
                    (user_id, username, cookie, proxy, now),
                )
            self.condition.notify_all()
            return len(fresh) if enroll is not None else None

    def instagram_onboarding(self, user_id):
        with self.condition:
            return {name: (state, detail) for name, state, detail in self.db.execute(
                "SELECT username, state, detail FROM instagram_onboarding WHERE user_id = ?", (user_id,)
            )}

    def set_instagram_onboarding(self, user_id, username, state, detail, delay):
        next_check = int(time.time()) + delay if delay is not None else None
        with self.condition, self.db:
            updated = self.db.execute(
                """UPDATE instagram_onboarding SET state = ?, detail = ?, next_check = ?
                   WHERE user_id = ? AND username = ?""",
                (state, detail, next_check, user_id, username),
            )
            self.condition.notify_all()
            return bool(updated.rowcount)

    def defer_instagram_onboarding(self, user_id, delay):
        until = int(time.time()) + delay
        with self.condition, self.db:
            self.db.execute("UPDATE instagram_onboarding SET next_check = ? WHERE user_id = ? AND next_check < ?",
                            (until, user_id, until))

    @contextmanager
    def instagram_job(self, user_id, username):
        with self.condition:
            account = self.get_instagram_account(user_id, username)
            cookie = parse_cookie_header(account["cookie"]) if account else {}
            identities = {("telegram_user", user_id), ("username", username.lower())}
            identities.update((name, cookie[name]) for name in ("ds_user_id", "sessionid") if cookie.get(name))
            claimed = self.running_instagram.isdisjoint(identities)
            if claimed:
                self.running_instagram.update(identities)
        try:
            yield claimed
        finally:
            if claimed:
                with self.condition:
                    self.running_instagram.difference_update(identities)

    def pending_instagram_reports(self, user_id):
        with self.condition:
            return {row[0] for row in self.db.execute(
                "SELECT username FROM instagram_order_reports WHERE user_id = ?",
                (user_id,),
            )}

    def has_instagram_report(self, user_id, account, order_id):
        with self.condition:
            return self.db.execute(
                "SELECT 1 FROM instagram_order_reports WHERE user_id = ? AND username = ? AND order_id = ?",
                (user_id, account, order_id),
            ).fetchone() is not None

    def save_instagram_report(self, user_id, account, order_id, operation, key_scope, expires, next_check):
        with self.condition, self.db:
            self.db.execute(
                "INSERT INTO instagram_order_reports VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, account, order_id, operation, key_scope, expires, next_check),
            )
            self.condition.notify_all()

    def finish_instagram_report(self, user_id, account, order_id, next_check=None):
        with self.condition, self.db:
            if next_check is None:
                self.db.execute(
                    "DELETE FROM instagram_order_reports WHERE user_id = ? AND username = ? AND order_id = ?",
                    (user_id, account, order_id),
                )
            else:
                self.db.execute(
                    """UPDATE instagram_order_reports SET next_check = ?
                       WHERE user_id = ? AND username = ? AND order_id = ?""",
                    (next_check, user_id, account, order_id),
                )
            self.condition.notify_all()

    def get_instagram_account(self, user_id, username):
        clean = username.strip().removeprefix("@").lower()
        with self.condition:
            row = self.db.execute(
                """SELECT username, cookie, proxy, status, last_error, updated_at
                   FROM instagram_accounts WHERE user_id = ? AND username = ?""",
                (user_id, clean),
            ).fetchone()
        if not row:
            return None
        return {
            "user_id": user_id,
            "username": row[0],
            "cookie": row[1],
            "proxy": row[2],
            "status": row[3],
            "last_error": row[4],
            "updated_at": row[5],
        }

    def list_instagram_accounts(self, user_id):
        with self.condition:
            rows = self.db.execute(
                """SELECT username, cookie, proxy, status, last_error, updated_at
                   FROM instagram_accounts WHERE user_id = ? ORDER BY username""",
                (user_id,),
            ).fetchall()
        return [
            {
                "user_id": user_id,
                "username": row[0],
                "cookie": row[1],
                "proxy": row[2],
                "status": row[3],
                "last_error": row[4],
                "updated_at": row[5],
            }
            for row in rows
        ]

    def usable_instagram_names(self, user_id):
        """Read only scheduler metadata; load the chosen account's credentials at execution."""
        with self.condition:
            return {name for (name,) in self.db.execute(
                """SELECT a.username FROM instagram_accounts a LEFT JOIN instagram_onboarding o
                     ON o.user_id = a.user_id AND o.username = a.username
                   WHERE a.user_id = ? AND a.cookie <> '' AND a.status <> 'auth_expired'
                     AND COALESCE(o.state, 'confirmed') = 'confirmed'""", (user_id,)
            )}

    def instagram_names_with_cookie(self, user_id):
        with self.condition:
            return [name for (name,) in self.db.execute(
                "SELECT username FROM instagram_accounts WHERE user_id = ? AND cookie <> '' ORDER BY username",
                (user_id,),
            )]

    def clear_instagram_cookies(self, user_id, username=None):
        sql = """UPDATE instagram_accounts SET cookie = '', status = 'no_cookie', last_error = '', updated_at = ?
                 WHERE user_id = ? AND cookie <> ''"""
        params = (int(time.time()), user_id)
        if username is not None:
            sql += " AND username = ?"
            params += (username,)
        with self.condition, self.db:
            return self.db.execute(sql, params).rowcount

    def update_instagram_session(self, user_id, account, new_cookie, status=None, detail=""):
        # Bind the snapshot to its owner even when both tenants have identical
        # usernames and cookies. A caller passing a foreign snapshot must not
        # update either tenant's credentials.
        if account.get("user_id") != user_id:
            return False
        with self.condition, self.db:
            old_uid = parse_cookie_header(account["cookie"]).get("ds_user_id")
            if new_cookie and old_uid and parse_cookie_header(new_cookie).get("ds_user_id") != old_uid:
                # A changed or missing identity is not a valid session refresh.
                # Quarantine only the still-current record; never overwrite a
                # newer login or store the untrusted cookie.
                self.db.execute(
                    """UPDATE instagram_accounts
                       SET status = 'auth_expired', last_error = ?, updated_at = ?
                       WHERE user_id = ? AND username = ? AND cookie = ? AND proxy = ?""",
                    ("Danh tính phiên thay đổi; cần xác minh lại.", int(time.time()),
                     user_id, account["username"], account["cookie"], account["proxy"]),
                )
                return False
            updated = self.db.execute(
                """UPDATE instagram_accounts
                   SET cookie = ?, status = COALESCE(?, status), last_error = COALESCE(?, last_error), updated_at = ?
                   WHERE user_id = ? AND username = ? AND cookie = ? AND proxy = ?""",
                (new_cookie or account["cookie"], status, detail[:200] if status else None, int(time.time()),
                 user_id, account["username"], account["cookie"], account["proxy"]),
            )
            return bool(updated.rowcount)

    def set_instagram_proxies(self, user_id, targeted, pool, target_order=None):
        now = int(time.time())
        with self.condition, self.db:
            existing = [
                row[0] for row in self.db.execute(
                    "SELECT username FROM instagram_accounts WHERE user_id = ? ORDER BY username", (user_id,)
                ).fetchall()
            ]
            existing_set = set(existing)
            ordered = [u for u in (target_order or []) if u in existing_set]
            for u in existing:
                if u not in ordered:
                    ordered.append(u)

            updated = 0
            missing = []
            for uname, proxy in targeted.items():
                clean = uname.strip().removeprefix("@").lower()
                if clean not in existing_set:
                    missing.append(clean)
                    continue
                self.db.execute(
                    "UPDATE instagram_accounts SET proxy = ?, updated_at = ? WHERE user_id = ? AND username = ?",
                    (proxy, now, user_id, clean),
                )
                updated += 1

            if pool and ordered:
                targets = [u for u in ordered if u not in targeted] or ordered
                for idx, uname in enumerate(targets):
                    proxy = pool[idx % len(pool)]
                    self.db.execute(
                        "UPDATE instagram_accounts SET proxy = ?, updated_at = ? WHERE user_id = ? AND username = ?",
                        (proxy, now, user_id, uname),
                    )
                    updated += 1
            return updated, missing

    def remove_instagram_account(self, user_id, username):
        clean = username.strip().removeprefix("@").lower()
        with self.condition, self.db:
            if clean == "all":
                self.db.execute("DELETE FROM instagram_onboarding WHERE user_id = ?", (user_id,))
                cur = self.db.execute("DELETE FROM instagram_accounts WHERE user_id = ?", (user_id,))
                return cur.rowcount
            self.db.execute("DELETE FROM instagram_onboarding WHERE user_id = ? AND username = ?", (user_id, clean))
            cur = self.db.execute(
                "DELETE FROM instagram_accounts WHERE user_id = ? AND username = ?",
                (user_id, clean),
            )
            return cur.rowcount

    def is_blocked(self, user_id):
        with self.condition:
            return self.db.execute("SELECT 1 FROM blocked_users WHERE user_id = ?", (user_id,)).fetchone() is not None

    def blocked_users(self):
        with self.condition:
            return {user_id for (user_id,) in self.db.execute("SELECT user_id FROM blocked_users")}

    def set_blocked(self, user_id, blocked, *, actor_id=None, admin_id=None):
        with self.condition, self.db:
            if actor_id is not None and (
                not self.is_admin(actor_id, admin_id) or user_id in {admin_id, self.deputy_admin_id(admin_id)}
            ):
                return False
            if blocked:
                self.db.execute("INSERT OR IGNORE INTO blocked_users VALUES (?)", (user_id,))
            else:
                self.db.execute("DELETE FROM blocked_users WHERE user_id = ?", (user_id,))
            return True

    def deputy_admin_id(self, admin_id):
        with self.condition:
            row = self.db.execute("SELECT user_id FROM deputy_admin WHERE id = 1 AND admin_id = ?", (admin_id,)).fetchone()
            return row[0] if row else None

    def is_admin(self, user_id, admin_id):
        return admin_id is not None and (user_id == admin_id or user_id == self.deputy_admin_id(admin_id))

    def set_deputy_admin(self, actor_id, admin_id, deputy_id):
        with self.condition, self.db:
            if admin_id is None or actor_id != admin_id or deputy_id == admin_id:
                return False
            if deputy_id is not None and self.is_blocked(deputy_id):
                return False
            old_deputy = self.deputy_admin_id(admin_id)
            self.db.execute("DELETE FROM deputy_admin")
            if deputy_id is not None:
                self.db.execute("INSERT INTO deputy_admin VALUES (1, ?, ?)", (admin_id, deputy_id))
            if old_deputy is not None and old_deputy != deputy_id:
                self.db.execute("DELETE FROM broadcast_drafts WHERE user_id = ?", (old_deputy,))
            return True

    def save_broadcast(self, user_id, draft_id, text):
        with self.condition, self.db:
            self.db.execute("INSERT OR REPLACE INTO broadcast_drafts VALUES (?, ?, ?)", (user_id, draft_id, text))

    def take_broadcast(self, user_id, draft_id, admin_id):
        with self.condition, self.db:
            if not self.is_admin(user_id, admin_id):
                return None
            row = self.db.execute("SELECT text FROM broadcast_drafts WHERE user_id = ? AND draft_id = ?",
                                  (user_id, draft_id)).fetchone()
            if row:
                self.db.execute("DELETE FROM broadcast_drafts WHERE user_id = ?", (user_id,))
            return row[0] if row else None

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
                             or not (data.startswith("menu:") or (is_admin_callback and self.is_admin(sender["id"], admin_id)))):
                        continue
                    message = {"chat": chat, "from": sender, "text": "/admin" if is_admin_callback else "/menu"}
                chat = message.get("chat", {})
                user_id = message.get("from", {}).get("id")
                if chat.get("type") != "private" or user_id is None or chat.get("id") != user_id:
                    continue
                text = (message.get("text") or message.get("caption") or "").strip()
                document = message.get("document", {})
                file_id = document.get("file_id") if document.get("file_name", "").lower().endswith(".txt") else None
                looks_like_names = (
                    (re.fullmatch(r"@?[a-zA-Z0-9._]{1,30}", text) and not text.isdecimal())
                    or "\n" in text or re.match(r"@?[a-zA-Z0-9._]{1,30}\|", text)
                )
                first_cmd = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text.startswith("/") else ""
                if file_id:
                    if first_cmd in {"/ig_proxy", "/ig_proxy_add"}:
                        text = "/ig_proxy"
                    else:
                        text = "/ig_add"
                elif has_instagram_cookie(text) and not first_cmd.startswith("/activate"):
                    if first_cmd == "/ig_add":
                        pass
                    elif not text.startswith("/") and ("|" in text or "\n" in text):
                        text = f"/ig_add {text}"
                    else:
                        text = "/ig_reject_credentials"
                elif user_id in users and not text.startswith("/") and looks_like_proxy_batch(text):
                    text = f"/ig_proxy {text}"
                elif user_id in users and not text.startswith("/") and looks_like_names:
                    text = f"/ig_add {text}"

                parts = text.split(maxsplit=1)
                if not parts or not parts[0].startswith("/"):
                    continue
                command = parts[0].split("@", 1)[0].lower()
                if not self_service and user_id not in users and command != "/id" and not self.is_admin(user_id, admin_id):
                    continue
                activation = command == "/activate"
                if activation and not self_service:
                    continue
                command_message = {"chat": {"type": "private", "id": user_id},
                                   "from": {"id": user_id}, "text": text}
                if activation:
                    command_message["text"] = "/activate"
                    command_message["message_id"] = message.get("message_id")
                payload_secret = None
                if command == "/ig_add":
                    command_message["text"] = "/ig_add"
                    if file_id:
                        command_message["ig_file"] = file_id
                        command_message["delete_message_id"] = message.get("message_id")
                    else:
                        raw_body = parts[1] if len(parts) > 1 else ""
                        if has_instagram_cookie(raw_body) or "|" in raw_body:
                            payload_secret = raw_body
                            command_message["delete_message_id"] = message.get("message_id")
                        else:
                            try:
                                command_message["ig_names"] = instagram_names(raw_body)
                            except ValueError:
                                command_message["ig_names"] = []
                elif command in {"/ig_proxy", "/ig_proxy_add"}:
                    command_message["text"] = "/ig_proxy"
                    if file_id:
                        command_message["ig_proxy_file"] = file_id
                        command_message["delete_message_id"] = message.get("message_id")
                    else:
                        raw_body = parts[1] if len(parts) > 1 else ""
                        if raw_body:
                            payload_secret = raw_body
                            command_message["delete_message_id"] = message.get("message_id")
                if callback:
                    field = "admin_callback" if is_admin_callback else "menu_callback"
                    command_message[field] = {"id": callback["id"], "data": data, "message_id": source["message_id"]}
                inserted = self.db.execute("INSERT OR IGNORE INTO pending VALUES (?, ?, ?)",
                                           (update["update_id"], user_id, json.dumps(command_message)))
                if inserted.rowcount:
                    if activation:
                        self.activations[update["update_id"]] = parts[1] if len(parts) == 2 else ""
                    if payload_secret is not None:
                        self.ig_payloads[update["update_id"]] = payload_secret
            self.db.execute("INSERT OR REPLACE INTO telegram_offset VALUES (1, ?, ?)",
                            (max(item["update_id"] for item in updates) + 1, int(time.time())))
            self.condition.notify_all()

    def take(self, users=None):
        with self.condition:
            while not self.stopping:
                if users is not None:
                    reports = self.db.execute(
                        """SELECT user_id, username, order_id, operation, key_scope, expires
                           FROM instagram_order_reports WHERE next_check <= ?
                             AND user_id NOT IN (SELECT user_id FROM blocked_users)
                           ORDER BY expires, next_check, user_id, username""",
                        (int(time.time()),),
                    )
                    for user_id, account, order_id, operation, key_scope, expires in reports:
                        if user_id in users and user_id not in self.running_users:
                            self.running_users.add(user_id)
                            return None, user_id, {"ig_report": (account, order_id, operation, key_scope, expires)}
                rows = self.db.execute("SELECT update_id, user_id, message FROM pending ORDER BY update_id")
                for update_id, user_id, message in rows:
                    if user_id not in self.running_users:
                        self.running_users.add(user_id)
                        message = json.loads(message)
                        if update_id in self.activations:
                            message["activation"] = self.activations.pop(update_id)
                        if update_id in self.ig_payloads:
                            message["ig_payload"] = self.ig_payloads.pop(update_id)
                        return update_id, user_id, message
                if users is not None:
                    due = self.db.execute(
                        """SELECT user_id, username FROM instagram_onboarding
                           WHERE next_check <= ? AND user_id NOT IN (SELECT user_id FROM blocked_users)
                           ORDER BY next_check, user_id, username""",
                        (int(time.time()),),
                    )
                    for user_id, username in due:
                        if user_id in users and user_id not in self.running_users:
                            self.running_users.add(user_id)
                            return None, user_id, {"ig_onboarding": username}
                self.condition.wait(timeout=5 if users is not None else None)
        return None

    def finish(self, update_id, user_id):
        with self.condition, self.db:
            if update_id is not None:
                self.db.execute("DELETE FROM pending WHERE update_id = ?", (update_id,))
            self.running_users.remove(user_id)
            self.condition.notify_all()

    def stop(self):
        with self.condition:
            self.stopping = True
            self.condition.notify_all()

    def close(self):
        self.db.close()
