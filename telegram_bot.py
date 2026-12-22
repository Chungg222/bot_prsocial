"""Bot Telegram dùng PR.SOCIAL ở chế độ Single qua long polling."""

import os
import re
import signal
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from admin_panel import admin_screen
from multiuser import UpdateQueue, load_users
from prsocial import PRSocialAPIError, PRSocialClient, load_config
from webkey import WebKeyGate, verify_endpoint


HELP = """PR.SOCIAL · nhận từng nhiệm vụ

/services [platform] [trang] — xem mã dịch vụ và số đơn đang mở
/accounts [platform] [trang] — xem tài khoản đã liên kết
/link <platform> <username> — liên kết tài khoản
/take <service_id> <username> — nhận nhiệm vụ và link
/done <order_id> <username> — xác nhận sau khi đã làm xong
/skip <order_id> <username> — bỏ qua nhiệm vụ
/broken <order_id> <username> — báo link hỏng hoặc không truy cập được
/id — xem Telegram ID của bạn

Ví dụ: /services tiktok rồi /take 12 ten_tai_khoan
Mở link và thực hiện nhiệm vụ trên tài khoản đã chọn. Bạn có 10 phút từ lúc nhận để xác nhận hoặc trả nhiệm vụ."""

PR_ERRORS = {
    "api_token_invalid": "Token PR.SOCIAL không hợp lệ hoặc đã bị thu hồi.",
    "empty": "Tạm thời chưa có nhiệm vụ phù hợp.",
    "flood": "PR.SOCIAL đang giới hạn yêu cầu hoặc tài khoản còn giữ nhiệm vụ.",
    "account_not_linked": "Tài khoản chưa được liên kết hoặc không còn hoạt động. Xem /accounts.",
    "account_check_pending": "Tài khoản đang chờ PR.SOCIAL kiểm tra.",
    "account_check_failed": "Tài khoản không đạt kiểm tra của PR.SOCIAL.",
    "account_not_confirmed": "Tài khoản cần xác minh trên PR.SOCIAL trước.",
    "account_identity_invalid": "Tên tài khoản không hợp lệ.",
    "account_limit": "Tài khoản đã chạm giới hạn thao tác.",
    "account_paused": "Tài khoản đang tạm nghỉ.",
    "service_id_invalid": "Mã dịch vụ không hợp lệ. Xem /services.",
    "platform_invalid": "Tên nền tảng không hợp lệ. Xem /services.",
    "platform_not_allowed": "Token PR.SOCIAL chưa được cấp quyền cho nền tảng này.",
    "order_not_taken": "Nhiệm vụ đã hết hạn, đã được xử lý hoặc không thuộc tài khoản này.",
    "completion_not_registered": "PR.SOCIAL đã đóng nhiệm vụ trước khi ghi nhận kết quả.",
    "network_error": "Mất kết nối với PR.SOCIAL. Yêu cầu có thể đã được xử lý.",
}

PAGE_SIZE = 12
BLOCKED_MESSAGE = "Telegram ID của bạn đang bị quản trị viên khóa quyền dùng bot."
ACTIVATION_HELP = (
    "Gửi /activate <key_WebKey> <token_PR_SOCIAL> trong chat riêng để kích hoạt hoặc đổi thông tin. "
    "Bot sẽ xóa tin nhắn chứa key và token sau khi nhận. Gửi /logout để gỡ thông tin đã lưu."
)


def positive_id(text):
    if not re.fullmatch(r"[0-9]{1,19}", text) or int(text) == 0:
        raise ValueError("ID hoặc số trang phải là số nguyên dương.")
    return int(text)


def run_command(client, command, args):
    if command in {"/start", "/help"}:
        return HELP

    if command in {"/services", "/accounts"}:
        if len(args) > 2:
            raise ValueError(f"Cú pháp: {command} [platform] [trang]")
        platform = args[0].lower() if args and not args[0].isdecimal() else None
        has_page = len(args) == 2 or (len(args) == 1 and platform is None)
        page = positive_id(args[-1]) if has_page else 1
        if command == "/services":
            services = client.get_services()["services"]
            services = [item for item in services if not platform or item["platform"] == platform]
            start = (page - 1) * PAGE_SIZE
            rows = [
                f"{s['service_id']} · {s['platform']} · {s['name'][:100]} · {s['available']} đơn · ${s['reward']}"
                for s in services[start:start + PAGE_SIZE]
            ]
            total = len(services)
        else:
            result = client.list_accounts(platform=platform, page=page, limit=PAGE_SIZE)
            rows = [
                f"{a['platform']} · {a['username'][:100]} · kiểm tra: {a.get('check_status') or '—'}"
                for a in result["accounts"]
            ]
            total = result["total"]
        if not rows:
            return "Không có kết quả ở trang này."
        if page * PAGE_SIZE < total:
            rows.append(f"Trang sau: {command} {platform + ' ' if platform else ''}{page + 1}")
        return "\n".join([f"Trang {page} · {total} kết quả", *rows])

    if command == "/link":
        if len(args) != 2:
            raise ValueError("Cú pháp: /link <platform> <username>")
        result = client.add_accounts(args[0].lower(), [args[1]])
        if any(result.get(key) for key in ("added", "reactivated", "already_yours")):
            return "Tài khoản đã liên kết. Xem /accounts để kiểm tra trạng thái."
        reasons = {"taken": "Tài khoản đã thuộc người khác.", "invalid": "Tên tài khoản không hợp lệ.",
                   "limit_reached": "Đã đạt giới hạn tài khoản.", "on_site": "Tài khoản đã liên kết trên trang PR.SOCIAL."}
        return next((message for key, message in reasons.items() if result.get(key)),
                    "PR.SOCIAL chưa xác nhận liên kết.")

    if command == "/take":
        if len(args) != 2:
            raise ValueError("Cú pháp: /take <service_id> <username>")
        service, account = args
        order = client.get_order(positive_id(service), account)["response"]
        order_id = order["id"]
        details = " / ".join(filter(None, (order.get("platform"), order.get("action"))))
        lines = [f"Nhiệm vụ #{order_id}" + (f" · {details}" if details else "")]
        reward = order.get("reward")
        delay = order.get("retry_after")
        if reward is not None:
            lines.append(f"Thưởng dự kiến ${reward}")
        lines.extend([f"Tài khoản {account}", order["url"], "", "Xử lý đơn trong vòng 10 phút."])
        if delay:
            lines.append(f"Nên chờ {delay} giây giữa các thao tác trên tài khoản này.")
        pair = f"{order_id} {account}"
        lines.extend([f"Hoàn thành: /done {pair}", f"Bỏ qua: /skip {pair}", f"Link hỏng: /broken {pair}"])
        return "\n".join(lines)

    actions = {"/done": client.check_order, "/skip": client.ignore_order, "/broken": client.cancel_order}
    if command not in actions:
        return "Lệnh không hợp lệ. Xem /help."
    if len(args) != 2:
        raise ValueError(f"Cú pháp: {command} <order_id> <username>")
    order_id = positive_id(args[0])
    result = actions[command](order_id, args[1])
    if result.get("ok") is not True:
        return "PR.SOCIAL chưa xác nhận kết quả."
    if command == "/done":
        if result.get("status") == "on_check":
            return f"Nhiệm vụ #{order_id} đang được PR.SOCIAL kiểm tra."
        reward = result.get("reward")
        return f"Đã xác nhận nhiệm vụ #{order_id}." + (f" Thưởng ${reward}." if reward is not None else "")
    return f"Đã bỏ qua nhiệm vụ #{order_id}." if command == "/skip" else f"Đã báo link hỏng cho nhiệm vụ #{order_id}."


def reply_to(message, owner_id, client, webkey=None):
    chat = message.get("chat", {})
    sender = message.get("from", {})
    parts = message.get("text", "").split()
    if chat.get("type") != "private" or not parts or not parts[0].startswith("/"):
        return None
    command, *args = parts
    command = command.split("@", 1)[0].lower()
    if command == "/id":
        return f"Telegram ID của bạn: {sender['id']}"
    if owner_id is None or sender.get("id") != owner_id:
        return None
    try:
        if any(len(arg) > 256 for arg in args):
            raise ValueError("Đối số quá dài. Hãy dùng tên tài khoản.")
        if webkey is not None and command not in {"/start", "/help"}:
            denial = webkey.denial()
            if denial is not None:
                return denial
        return run_command(client, command, args)
    except PRSocialAPIError as err:
        message = PR_ERRORS.get(err.code, "PR.SOCIAL đang không thể xử lý yêu cầu.")
        retry = err.retry_after
        if type(retry) is int and retry > 0:
            message += f" Vui lòng thử lại sau {retry} giây."
        return message
    except ValueError as err:
        return str(err)
    except (KeyError, TypeError):
        return "Phản hồi PR.SOCIAL thiếu dữ liệu cần thiết."


class TelegramError(Exception):
    def __init__(self, code, retry_after=5):
        super().__init__(f"Telegram API: lỗi {code}.")
        self.code = code
        self.retry_after = retry_after


def telegram(session, token, method, **payload):
    try:
        response = session.post(f"https://api.telegram.org/bot{token}/{method}", json=payload,
                                timeout=(5, 40), allow_redirects=False)
        data = response.json()
    except (requests.RequestException, ValueError):
        raise TelegramError(0) from None
    if not data.get("ok"):
        raise TelegramError(data.get("error_code", response.status_code),
                            data.get("parameters", {}).get("retry_after", 5))
    return data["result"]


def get_updates(session, token, offset, limit=100, admin_enabled=False):
    allowed_updates = ["message", "callback_query"] if admin_enabled else ["message"]
    while True:
        try:
            return telegram(session, token, "getUpdates", timeout=25, offset=offset,
                            limit=limit, allowed_updates=allowed_updates)
        except TelegramError as err:
            if err.code in {401, 404, 409}:
                raise SystemExit(f"{err} Kiểm tra token, webhook hoặc tiến trình bot đang chạy.") from None
            print(err, flush=True)
            time.sleep(err.retry_after)


def send_reply(session, token, message, reply, keyboard=None, edit_id=None):
    if not reply:
        return
    payload = {"chat_id": message["chat"]["id"], "text": reply,
               "link_preview_options": {"is_disabled": True}}
    method = "sendMessage"
    if keyboard is not None:
        payload["reply_markup"] = {"inline_keyboard": keyboard}
    if edit_id is not None:
        method = "editMessageText"
        payload["message_id"] = edit_id
    for attempt in range(2):
        try:
            telegram(session, token, method, **payload)
            return
        except TelegramError as err:
            if attempt or (err.code not in {0, 429} and err.code < 500):
                print(f"Không gửi được phản hồi. {err}", flush=True)
                return
            time.sleep(err.retry_after)


def poll(session, token, owner_id, client, webkey=None):
    offset = 0
    while True:
        for update in get_updates(session, token, offset):
            message = update.get("message", {})
            reply = reply_to(message, owner_id, client, webkey)
            send_reply(session, token, message, reply)
            offset = update["update_id"] + 1


def activate_user(inbox, users, user_id, credentials, url):
    if inbox.is_blocked(user_id):
        return BLOCKED_MESSAGE
    if credentials is None:
        return "Lệnh kích hoạt bị gián đoạn khi bot khởi động lại. Hãy gửi lại lệnh /activate."
    args = credentials.split()
    if len(args) != 2:
        return ACTIVATION_HELP
    key, api_token = args
    if not re.fullmatch(r"[A-Z0-9-]{4,64}", key.upper()) or not re.fullmatch(r"prsa_[A-Za-z0-9_-]{1,250}", api_token):
        return "Định dạng key hoặc token không hợp lệ. Dùng /activate <key_WebKey> <token_PR_SOCIAL>."
    if not inbox.token_available(user_id, api_token):
        return "Token PR.SOCIAL đã liên kết với Telegram ID khác."

    client = PRSocialClient(api_token, timeout=10)
    saved = False
    try:
        webkey = WebKeyGate(client.session, url, key, user_id)
        if not isinstance(client.get_services().get("services"), list):
            return "Chưa xác thực được token PR.SOCIAL. Hãy thử lại sau."
        denial = webkey.denial()
        if denial is not None:
            return denial
        if not inbox.save_profile(user_id, api_token, key):
            return BLOCKED_MESSAGE
        previous = users.get(user_id)
        users[user_id] = (client, webkey)
        saved = True
        if previous:
            previous[0].session.close()
        return "Đã kích hoạt hồ sơ Telegram của bạn. Gửi /services để bắt đầu."
    except PRSocialAPIError as err:
        return PR_ERRORS.get(err.code, "Chưa xác thực được token PR.SOCIAL. Hãy thử lại sau.")
    except sqlite3.IntegrityError:
        return "Token PR.SOCIAL đã liên kết với Telegram ID khác."
    finally:
        if not saved:
            client.session.close()


def process_users(inbox, token, users, self_service_url=None, admin_id=None):
    with requests.Session() as session:
        while (job := inbox.take()) is not None:
            update_id, user_id, message = job
            client, webkey = users.get(user_id, (None, None))
            try:
                command = message["text"].split(maxsplit=1)[0].split("@", 1)[0].lower()
                if command == "/admin":
                    if user_id != admin_id or message["chat"]["id"] != admin_id:
                        send_reply(session, token, message, "Bảng điều khiển dành cho quản trị viên.")
                        continue
                    callback = message.get("admin_callback")
                    if callback:
                        try:
                            telegram(session, token, "answerCallbackQuery", callback_query_id=callback["id"])
                        except TelegramError:
                            pass
                    action = callback["data"] if callback else "admin:home"
                    text, keyboard = admin_screen(inbox, set(users.copy()), admin_id, action)
                    send_reply(session, token, message, text, keyboard=keyboard,
                               edit_id=callback["message_id"] if callback else None)
                    continue
                if self_service_url and command == "/activate":
                    try:
                        deleted = telegram(session, token, "deleteMessage", chat_id=user_id,
                                           message_id=message.get("message_id"))
                    except TelegramError:
                        deleted = False
                    reply = activate_user(inbox, users, user_id, message.pop("activation", None), self_service_url)
                    if not deleted:
                        reply += " Bạn hãy xóa tin nhắn kích hoạt trong chat."
                elif self_service_url and command == "/logout":
                    inbox.delete_profile(user_id)
                    if users.pop(user_id, None) is not None:
                        client.session.close()
                    reply = "Đã gỡ thông tin xác thực của bạn khỏi bot."
                elif command != "/id" and inbox.is_blocked(user_id):
                    reply = BLOCKED_MESSAGE
                elif self_service_url and client is None and command != "/id":
                    reply = ACTIVATION_HELP
                else:
                    reply = reply_to(message, user_id if client is not None else None, client, webkey)
                    if self_service_url and command in {"/start", "/help"}:
                        reply += "\n\n" + ACTIVATION_HELP
                send_reply(session, token, message, reply)
            except Exception:
                print(f"Lỗi xử lý cập nhật Telegram #{update_id}.", flush=True)
                send_reply(session, token, message, "Không xử lý được lệnh. Vui lòng thử lại.")
            finally:
                inbox.finish(update_id, user_id)


def poll_multiuser(session, token, users, inbox, self_service_url=None, admin_id=None):
    with ThreadPoolExecutor(max_workers=4) as workers:
        running = [workers.submit(process_users, inbox, token, users, self_service_url, admin_id) for _ in range(4)]
        try:
            while True:
                for worker in running:
                    if worker.done():
                        worker.result()
                limit = inbox.limit()
                if not limit:
                    time.sleep(1)
                    continue
                updates = get_updates(session, token, inbox.offset(), limit, admin_enabled=admin_id is not None)
                inbox.add(updates, users, bool(self_service_url), admin_id)
        finally:
            inbox.stop()


def run_multiuser(token, users_path, self_service=False):
    url = os.getenv("WEBKEY_URL", "").strip()
    admin = os.getenv("TELEGRAM_ADMIN_ID", "").strip()
    if admin and not re.fullmatch(r"[1-9][0-9]{0,15}", admin):
        raise SystemExit("TELEGRAM_ADMIN_ID phải là Telegram ID dạng số nguyên dương.")
    admin_id = int(admin) if admin else None
    default_queue = Path(users_path).with_name("telegram_queue.sqlite3") if users_path else Path("bot-data/telegram_queue.sqlite3")
    queue_path = Path(os.getenv("TELEGRAM_QUEUE_DB") or default_queue)
    users = {}
    inbox = None
    try:
        verify_endpoint(url)
        queue_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        inbox = UpdateQueue(queue_path)
        profiles = inbox.profiles() if self_service else load_users(users_path)
        for user_id, (api_token, key) in profiles.items():
            client = PRSocialClient(api_token)
            users[user_id] = (client, WebKeyGate(client.session, url, key, user_id))
        print(f"Bot nhiều người đang chạy với {len(users)} hồ sơ.", flush=True)
        with requests.Session() as session:
            poll_multiuser(session, token, users, inbox, url if self_service else None, admin_id)
    except ValueError as err:
        raise SystemExit(str(err)) from None
    except (OSError, sqlite3.Error):
        raise SystemExit("Kiểm tra file cấu hình người dùng và đường dẫn SQLite của bot.") from None
    finally:
        if inbox is not None:
            inbox.close()
        for client, _ in users.values():
            client.session.close()


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Hãy đặt TELEGRAM_BOT_TOKEN bằng token do BotFather cấp.")
    users_path = os.getenv("TELEGRAM_USERS_FILE", "").strip()
    owner = os.getenv("TELEGRAM_OWNER_ID", "").strip()
    admin = os.getenv("TELEGRAM_ADMIN_ID", "").strip()
    self_service = os.getenv("TELEGRAM_SELF_SERVICE", "").strip()
    if self_service not in {"", "0", "1"}:
        raise SystemExit("TELEGRAM_SELF_SERVICE phải là 1 để bật, 0 để tắt hoặc để trống.")
    auto_self_service = bool(admin) and not (users_path or owner)
    if self_service == "1" or (not self_service and auto_self_service):
        run_multiuser(token, None, self_service=True)
        return
    if users_path:
        run_multiuser(token, users_path)
        return
    try:
        owner_id = positive_id(owner) if owner else None
    except ValueError:
        raise SystemExit("TELEGRAM_OWNER_ID phải là Telegram ID dạng số nguyên dương.") from None
    config = load_config()
    api_token = os.getenv("PR_SOCIAL_API_TOKEN") or config.get("api_token", "")
    if owner_id and (not isinstance(api_token, str) or not api_token.strip()):
        raise SystemExit("Hãy cấu hình token PR.SOCIAL trong config.json hoặc PR_SOCIAL_API_TOKEN.")
    webkey_url = os.getenv("WEBKEY_URL", "").strip()
    webkey_license = os.getenv("WEBKEY_LICENSE_KEY", "").strip()
    if bool(webkey_url) != bool(webkey_license):
        raise SystemExit("Ở chế độ một người, hãy đặt cả WEBKEY_URL và WEBKEY_LICENSE_KEY. "
                         "Để người dùng tự kích hoạt, đặt TELEGRAM_SELF_SERVICE=1.")
    client = PRSocialClient(api_token if owner_id else "", program_header=config.get("program_header"))
    with requests.Session() as session:
        try:
            webkey = WebKeyGate(session, webkey_url, webkey_license, owner_id) if webkey_url and owner_id else None
        except ValueError:
            raise SystemExit("Kiểm tra lại địa chỉ HTTPS WebKey và định dạng WEBKEY_LICENSE_KEY.") from None
        if webkey is not None:
            print("Xác thực WebKey đã bật.", flush=True)
        print("Bot đang chạy. Gửi /start trong chat riêng." if owner_id else
              "Chế độ thiết lập. Gửi /id trong chat riêng để lấy TELEGRAM_OWNER_ID.", flush=True)
        poll(session, token, owner_id, client, webkey)


def stop_bot(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    signal.signal(signal.SIGTERM, stop_bot)
    try:
        main()
    except KeyboardInterrupt:
        print("Đã dừng bot.")
