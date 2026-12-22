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
from bot_menu import MENU_COMMANDS, MENU_PAGES, menu_keyboard, order_buttons
from multiuser import UpdateQueue, instagram_names, load_users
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
/ig_queue — xem hàng chờ Instagram và cách cấu hình
/ig_status [username] — xem trạng thái xác minh Instagram
/ig_limits [username] — xem hạn mức Instagram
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
    "account_not_confirmed": "Tài khoản Instagram cần hoàn thành đơn Like đầu tiên và chờ PR.SOCIAL xác minh.",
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


def order_message(order, account):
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


def run_command(client, command, args, inbox=None, user_id=None):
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
        return order_message(order, account)

    actions = {"/done": client.check_order, "/skip": client.ignore_order, "/broken": client.cancel_order}
    if command not in actions:
        return "Lệnh không hợp lệ. Xem /help."
    if len(args) != 2:
        raise ValueError(f"Cú pháp: {command} <order_id> <username>")
    order_id = positive_id(args[0])
    state = inbox.instagram_queue(user_id) if inbox is not None else None
    assignment = state["assignment"] if state else None
    queue_order = bool(assignment and order_id == assignment["id"]
                       and args[1].removeprefix("@").lower() == assignment["account"])
    try:
        result = actions[command](order_id, args[1])
    except PRSocialAPIError as err:
        if queue_order and err.code in {"order_not_taken", "completion_not_registered"}:
            state["assignment"] = None
            inbox.save_instagram_queue(user_id, state)
        raise
    if result.get("ok") is not True:
        return "PR.SOCIAL chưa xác nhận kết quả."
    if queue_order:
        state["assignment"] = None
        inbox.save_instagram_queue(user_id, state)
    if command == "/done":
        if result.get("status") == "on_check":
            return f"Nhiệm vụ #{order_id} đang được PR.SOCIAL kiểm tra."
        reward = result.get("reward")
        return f"Đã xác nhận nhiệm vụ #{order_id}." + (f" Thưởng ${reward}." if reward is not None else "")
    return f"Đã bỏ qua nhiệm vụ #{order_id}." if command == "/skip" else f"Đã báo link hỏng cho nhiệm vụ #{order_id}."


def instagram_command(client, command, args, message, inbox, user_id, get_file):
    state = inbox.instagram_queue(user_id)
    accounts = state["accounts"]
    if command in {"/ig_status", "/ig_limits"}:
        if len(args) > 1 or (not args and not accounts):
            raise ValueError(f"Nhập {command} <username> hoặc thêm tài khoản vào hàng chờ.")
        account = instagram_names(args[0])[0] if args else accounts[0]
        if command == "/ig_status":
            rows = client.confirm_instagram_accounts(usernames=[account])["accounts"]
            if not rows:
                return f"PR.SOCIAL chưa trả trạng thái xác minh cho @{account}."
            item = rows[0]
            labels = {"none": "Cần hoàn thành Like đầu tiên", "waiting": "Đang chờ bạn Like bài xác minh",
                      "checking": "Đang được PR.SOCIAL kiểm tra", "failed": "Lần xác minh trước chưa đạt",
                      "confirmed": "Đã xác minh"}
            lines = [f"Xác minh @{account}", labels.get(item.get("state"), "Chưa rõ trạng thái")]
            if item.get("post_url"):
                lines.append(item["post_url"])
            if item.get("retry_after"):
                lines.append(f"Kiểm tra lại sau {item['retry_after']} giây.")
            return "\n".join(lines)
        rows = client.get_instagram_limits(usernames=[account])["accounts"]
        if not rows:
            return f"PR.SOCIAL chưa trả hạn mức cho @{account}."
        lines = [f"Hạn mức @{account}"]
        for action in ("like", "follow"):
            limits = rows[0].get(action)
            if limits is not None:
                hour, day = limits["hour"], limits["day"]
                lines.append(f"{action.title()} · giờ {hour['used']}/{hour['cap']} · ngày {day['used']}/{day['cap']}"
                             f" · chờ {limits.get('wait', 0)} giây")
        return "\n".join(lines)
    if command == "/ig_queue":
        current = f"@{accounts[0]}" if accounts else "chưa có"
        return (f"Instagram · {len(accounts)} tài khoản · tiếp theo {current}\n"
                f"Chế độ {state['mode']} · lượt hiện tại {state['issued']}/{state['quota']} nhiệm vụ\n\n"
                "Gửi file .txt mỗi dòng một username, hoặc /ig_add <username>.\n"
                "/ig_set <follow|like|mixed> <số đơn mỗi lượt>\n"
                "/ig_next — nhận một đơn · /ig_skip_account — sang tài khoản kế\n"
                "/ig_remove <username> — gỡ tài khoản khỏi hàng chờ")
    if command == "/ig_add":
        names = get_file(message["ig_file"]) if "ig_file" in message else message.get("ig_names", [])
        if not names:
            raise ValueError("Mỗi dòng chỉ gồm một tên Instagram. Không gửi cookie hoặc proxy.")
        fresh = [name for name in names if name not in accounts]
        if len(accounts) + len(fresh) > 500:
            raise ValueError("Hàng chờ chứa tối đa 500 tài khoản Instagram.")
        accounts.extend(fresh)
        inbox.save_instagram_queue(user_id, state)
        return f"Đã thêm {len(fresh)} tài khoản vào hàng chờ. Tổng {len(accounts)}. Xem /ig_queue."
    if command == "/ig_set":
        mode = args[0].lower() if len(args) == 2 else ""
        if mode == "tym":
            mode = "like"
        if mode not in {"follow", "like", "mixed"}:
            raise ValueError("Dùng /ig_set <follow|like|tym|mixed> <số nhiệm vụ mỗi lượt>.")
        state.update(mode=mode, quota=positive_id(args[1]), issued=0, next_action="like")
        inbox.save_instagram_queue(user_id, state)
        return f"Đã chọn {state['mode']} với {state['quota']} nhiệm vụ mỗi tài khoản trong một lượt."
    if command == "/ig_remove":
        if len(args) != 1:
            raise ValueError("Dùng /ig_remove <username>.")
        account = instagram_names(args[0])[0]
        if account not in accounts:
            return "Tài khoản này không có trong hàng chờ."
        if account == accounts[0]:
            state["issued"] = 0
        accounts.remove(account)
        inbox.save_instagram_queue(user_id, state)
        return f"Đã gỡ @{account} khỏi hàng chờ."
    if assignment := state["assignment"]:
        remaining = int(assignment["expires"] - time.time())
        if remaining > 0:
            return f"Bạn đang giữ một đơn Instagram · còn {remaining} giây.\n\n{assignment['reply']}"
    if not accounts:
        return "Hàng chờ trống. Gửi file .txt hoặc dùng /ig_add <username>."
    if command == "/ig_skip_account":
        accounts.append(accounts.pop(0))
        state["issued"] = 0
        inbox.save_instagram_queue(user_id, state)
        return f"Tài khoản tiếp theo là @{accounts[0]}. Gửi /ig_next để nhận đơn."

    mode = state["mode"]
    available = {service["action"]: service["service_id"] for service in client.get_services()["services"]
                 if service["platform"] == "instagram" and service["action"] in {"like", "follow"}
                 and service["available"] > 0}
    action = state["next_action"] if mode == "mixed" else mode
    if mode == "mixed" and action not in available:
        action = "follow" if action == "like" else "like"
    if action not in available:
        return "Hiện chưa có đơn Instagram cho lựa chọn này."
    account = accounts[0]
    order = client.get_order(available[action], account)["response"]
    reply = order_message(order, account)
    state["assignment"] = {"id": order["id"], "account": account, "expires": time.time() + 600,
                           "reply": reply, "url": order["url"]}
    state["next_action"] = "follow" if action == "like" else "like"
    state["issued"] += 1
    if state["issued"] >= state["quota"]:
        accounts.append(accounts.pop(0))
        state["issued"] = 0
    inbox.save_instagram_queue(user_id, state)
    return reply


def reply_to(message, owner_id, client, webkey=None, inbox=None, get_file=None):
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
        ig_commands = {"/ig_queue", "/ig_add", "/ig_set", "/ig_remove", "/ig_skip_account", "/ig_next",
                       "/ig_status", "/ig_limits"}
        if inbox is not None and command in ig_commands:
            return instagram_command(client, command, args, message, inbox, owner_id, get_file)
        return run_command(client, command, args, inbox, owner_id)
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


def read_instagram_file(session, token, file_id):
    try:
        info = telegram(session, token, "getFile", file_id=file_id)
        path = info.get("file_path", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", path) or ".." in path.split("/"):
            raise ValueError("Telegram không trả đường dẫn file hợp lệ.")
        data = bytearray()
        url = f"https://api.telegram.org/file/bot{token}/{path}"
        with session.get(url, timeout=(5, 10), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise ValueError("Telegram chưa tải được file danh sách.")
            for chunk in response.iter_content(4096):
                data.extend(chunk)
                if len(data) > 16 * 1024:
                    raise ValueError("File danh sách cần nhỏ hơn hoặc bằng 16 KB.")
        return instagram_names(data.decode("utf-8-sig"))
    except (TelegramError, requests.RequestException):
        raise ValueError("Không tải được file danh sách từ Telegram. Vui lòng thử lại.") from None
    except UnicodeDecodeError:
        raise ValueError("Hãy lưu file danh sách dưới dạng TXT UTF-8.") from None


def get_updates(session, token, offset, limit=100, with_callbacks=False):
    allowed_updates = ["message", "callback_query"] if with_callbacks else ["message"]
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
        return "Đã kích hoạt hồ sơ Telegram của bạn. Gửi /start để mở menu."
    except PRSocialAPIError as err:
        return PR_ERRORS.get(err.code, "Chưa xác thực được token PR.SOCIAL. Hãy thử lại sau.")
    except sqlite3.IntegrityError:
        return "Token PR.SOCIAL đã liên kết với Telegram ID khác."
    finally:
        if not saved:
            client.session.close()


def user_menu(message, user_id, client, webkey, inbox, action, self_service, is_admin):
    activated = client is not None
    keyboard = menu_keyboard("menu:home", activated, self_service, is_admin)
    if action == "menu:id":
        return f"Telegram ID của bạn: {user_id}", keyboard
    if inbox.is_blocked(user_id):
        return BLOCKED_MESSAGE, []
    if action == "menu:home":
        status = "Hồ sơ đã kích hoạt. Chọn chức năng bên dưới." if activated else "Mở mục Kích hoạt để thiết lập hồ sơ."
        return f"PR.SOCIAL\n\n{status}", keyboard
    if action == "menu:help":
        return HELP, menu_keyboard(action, activated, self_service, is_admin)
    if action == "menu:profile":
        return ACTIVATION_HELP, menu_keyboard(action, activated, self_service, is_admin)
    if not activated:
        return ACTIVATION_HELP, keyboard

    state = inbox.instagram_queue(user_id)
    assignment = state["assignment"]
    command = MENU_COMMANDS.get(action)
    page = "menu:instagram" if action in {"menu:next", "menu:skip_account", "menu:status", "menu:limits",
                                         "menu:ig_accounts", "menu:ig_services"} else "menu:home"
    if action == "menu:instagram":
        command, page = "/ig_queue", "menu:instagram"
    elif action == "menu:import":
        return ("Gửi file TXT UTF-8 hoặc dán mỗi username trên một dòng, không kèm cookie hay proxy.\n"
                "Liên kết qua /link instagram <username> và gỡ khỏi hàng chờ qua /ig_remove <username>.",
                menu_keyboard(action, activated, self_service, is_admin))
    elif action == "menu:settings":
        return (f"Chế độ hiện tại: {state['mode']} · {state['quota']} đơn/lượt.\n"
                "Chọn bên dưới hoặc dùng /ig_set <follow|like|mixed> <số đơn mỗi lượt>.",
                menu_keyboard(action, activated, self_service, is_admin))
    elif mode := re.fullmatch(r"menu:mode:(follow|like|mixed)", action):
        command, page = f"/ig_set {mode[1]} {state['quota']}", "menu:settings"
    elif quota := re.fullmatch(r"menu:quota:([135])", action):
        command, page = f"/ig_set {state['mode']} {quota[1]}", "menu:settings"
    elif finish := re.fullmatch(r"menu:order:(done|skip|broken):([0-9]{1,19}):([0-9]{1,16})", action):
        current = f"{assignment['id']}:{int(assignment['expires'] * 1000)}" if assignment else ""
        if not assignment or assignment["expires"] <= time.time() or current != f"{finish[2]}:{finish[3]}":
            return "Nút này thuộc một đơn đã hết hạn hoặc không còn được giữ.", menu_keyboard("menu:instagram", True, self_service, is_admin)
        command, page = f"/{finish[1]} {assignment['id']} {assignment['account']}", "menu:instagram"
    if command is None:
        return "Mở lại menu để tiếp tục.", keyboard
    reply = reply_to(dict(message, text=command), user_id, client, webkey, inbox)
    if action == "menu:next":
        assignment = inbox.instagram_queue(user_id)["assignment"]
        if assignment and assignment["reply"] in reply:
            return reply, order_buttons(assignment)
    return reply, menu_keyboard(page, activated, self_service, is_admin)


def process_users(inbox, token, users, self_service_url=None, admin_id=None):
    with requests.Session() as session:
        while (job := inbox.take()) is not None:
            update_id, user_id, message = job
            client, webkey = users.get(user_id, (None, None))
            try:
                command = message["text"].split(maxsplit=1)[0].split("@", 1)[0].lower()
                menu_callback = message.get("menu_callback")
                admin_callback = message.get("admin_callback")
                callback = menu_callback or admin_callback
                if callback:
                    try:
                        telegram(session, token, "answerCallbackQuery", callback_query_id=callback["id"])
                    except TelegramError:
                        pass
                action = menu_callback["data"] if menu_callback else "menu:home"
                if command == "/admin" or action == "menu:admin":
                    if user_id != admin_id or message["chat"]["id"] != admin_id:
                        send_reply(session, token, message, "Bảng điều khiển dành cho quản trị viên.")
                        continue
                    admin_action = admin_callback["data"] if admin_callback else "admin:home"
                    text, keyboard = admin_screen(inbox, set(users.copy()), admin_id, admin_action)
                    send_reply(session, token, message, text, keyboard=keyboard,
                               edit_id=callback["message_id"] if callback else None)
                    continue
                if menu_callback or command in {"/start", "/menu"}:
                    text, keyboard = user_menu(message, user_id, client, webkey, inbox, action,
                                               bool(self_service_url), user_id == admin_id)
                    edit_id = menu_callback["message_id"] if menu_callback and action in MENU_PAGES else None
                    send_reply(session, token, message, text, keyboard=keyboard, edit_id=edit_id)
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
                    reply = reply_to(message, user_id if client is not None else None, client, webkey,
                                     inbox, lambda file_id: read_instagram_file(session, token, file_id))
                    if self_service_url and command in {"/start", "/help"}:
                        reply += "\n\n" + ACTIVATION_HELP
                if command == "/ig_next" and reply:
                    assignment = inbox.instagram_queue(user_id)["assignment"]
                    if assignment and assignment["reply"] in reply:
                        send_reply(session, token, message, reply, keyboard=order_buttons(assignment))
                        continue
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
                updates = get_updates(session, token, inbox.offset(), limit, with_callbacks=True)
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
