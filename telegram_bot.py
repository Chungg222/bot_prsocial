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

from admin_panel import admin_screen, button
from bot_menu import (
    MENU_COMMANDS,
    auto_next_keyboard,
    cookie_list_menu,
    ig_list_keyboard,
    ig_pr_keyboard,
    ig_remove_confirm_keyboard,
    ig_status_keyboard,
    is_editable_menu_action,
    menu_keyboard,
    order_buttons,
    paged_list_keyboard,
    parse_paged_menu_action,
)
from ig_engine import (
    InstagramWebClient,
    looks_like_proxy_batch,
    mask_proxy_url,
    parse_ig_account_lines,
    parse_proxy_lines,
)
from ig_worker import (
    InstagramWorkerManager, onboard_instagram_account, ready_instagram_accounts,
    settle_instagram_report, take_and_execute_ig_order,
)
from multiuser import IG_CREDENTIAL_WARNING, UpdateQueue, has_instagram_cookie, instagram_names, load_users
from order_log import OrderTrace, emit_order_failure, format_user_log
from prsocial import PRSocialAPIError, PRSocialClient, load_config
from webkey import WebKeyGate, verify_endpoint


HELP = """✨ PR.SOCIAL · Auto Instagram Cookie

🎛 Điều khiển trực tiếp bằng nút bấm qua /start hoặc /menu.

📥 Nạp tài khoản & Proxy:
Dán trực tiếp hoặc gửi file `.txt` (tự nhận diện & xóa tin nhắn nhạy cảm):
• `username|cookie` hoặc `username|cookie|proxy`
• `username|proxy` hoặc mỗi dòng 1 proxy (`ip:port:user:pass`, `socks5://...`)
Bot tự liên kết và xác minh trên PR.SOCIAL. Xem trạng thái trong Đội hình IG.

⌨️ Lệnh nhanh:
• /ig_run [số_đơn] · /ig_stop · /ig_auto_status
• /ig_error_log [số] để xem; /ig_error_log on hoặc off để bật/tắt tự gửi log (mặc định tắt).
• /ig_next · /ig_check [user] · /ig_verify [user|all]
• /services · /accounts · /id"""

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
BLOCKED_MESSAGE = "🔒 Telegram ID của bạn đang bị quản trị viên khóa quyền dùng bot."
ACTIVATION_HELP = (
    "🔐 Gửi `/activate <key_WebKey> <token_PR_SOCIAL>` trong chat riêng để kích hoạt hồ sơ.\n"
    "Bot sẽ tự xóa tin nhắn chứa key và token ngay sau khi nhận."
)


def positive_id(text):
    if not re.fullmatch(r"[0-9]{1,19}", text) or int(text) == 0:
        raise ValueError("ID hoặc số trang phải là số nguyên dương.")
    return int(text)


def order_message(order, account):
    order_id = order["id"]
    details = " / ".join(filter(None, (order.get("platform"), order.get("action"))))
    lines = [f"🎯 Nhiệm vụ #{order_id}" + (f" · {details}" if details else "")]
    reward = order.get("reward")
    delay = order.get("retry_after")
    if reward is not None:
        lines.append(f"💰 Thưởng dự kiến: ${reward}")
    lines.extend([f"👤 Tài khoản: @{account.removeprefix('@')}", f"🔗 {order['url']}", "", "⏱ Xử lý đơn trong vòng 10 phút."])
    if delay:
        lines.append(f"💤 Nên chờ {delay} giây giữa các thao tác trên tài khoản này.")
    pair = f"{order_id} {account}"
    lines.extend([f"✅ Hoàn thành: /done {pair}", f"⏭ Bỏ qua: /skip {pair}", f"🔗 Link hỏng: /broken {pair}"])
    return "\n".join(lines)


def _format_paged_list(client, kind, platform=None, page=1):
    if kind == "services":
        services = client.get_services()["services"]
        services = [item for item in services if not platform or item["platform"] == platform]
        total = len(services)
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, pages)
        start = (page - 1) * PAGE_SIZE
        rows = [
            f"• `{s.get('service_id', '?')}` · {s.get('platform', '?')} · {str(s.get('name') or s.get('action') or '')[:60]}"
            f" · {s.get('available', '?')} đơn · ${s.get('reward', '?')}"
            for s in services[start:start + PAGE_SIZE]
        ]
        title = "📋 Dịch vụ PR.SOCIAL"
    else:
        result = client.list_accounts(platform=platform, page=page, limit=PAGE_SIZE)
        total = result["total"]
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        status_icons = {"passed": "🟢", "skipped": "⚪️", "pending": "🟡", "failed": "🔴"}
        rows = [
            f"• {status_icons.get(a.get('check_status'), '▫️')} {a.get('platform', '?')}"
            f" · @{str(a.get('username') or '')[:60]} ({a.get('check_status') or '—'})"
            for a in result["accounts"]
        ]
        title = "👤 Tài khoản liên kết PR.SOCIAL"
    plat_tag = f" ({platform})" if platform else ""
    if not rows:
        return f"{title}{plat_tag}\n\nKhông có kết quả ở trang này.", pages
    header = f"{title}{plat_tag} · Trang {page}/{pages} ({total} kết quả)"
    return "\n".join([header, "──────────────", *rows]), pages


def run_command(client, command, args, inbox=None, user_id=None):
    if command in {"/start", "/help"}:
        return HELP

    if command in {"/services", "/accounts"}:
        if len(args) > 2:
            raise ValueError(f"Cú pháp: {command} [platform] [trang]")
        platform = args[0].lower() if args and not args[0].isdecimal() else None
        has_page = len(args) == 2 or (len(args) == 1 and platform is None)
        page = positive_id(args[-1]) if has_page else 1
        kind = "services" if command == "/services" else "accounts"
        text, pages = _format_paged_list(client, kind, platform=platform, page=page)
        if page < pages and "Không có kết quả" not in text:
            text += f"\n\nTrang sau: {command} {platform + ' ' if platform else ''}{page + 1}"
        return text

    if command == "/take":
        if len(args) != 2:
            raise ValueError("Cú pháp: /take <service_id> <username>")
        service, account = args
        if inbox is not None:
            assignment = inbox.instagram_queue(user_id)["assignment"]
            if assignment and assignment["expires"] > time.time():
                return f"Bạn đang giữ một đơn thủ công.\n\n{assignment['reply']}"
        order = client.get_order(positive_id(service), account)["response"]
        reply = order_message(order, account)
        if inbox is not None:
            with inbox.condition:
                state = inbox.instagram_queue(user_id)
                state["assignment"] = {
                    "id": order["id"], "account": account.removeprefix("@").lower(),
                    "expires": time.time() + 600, "reply": reply, "url": order["url"],
                }
                inbox.save_instagram_queue(user_id, state)
        return reply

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


IG_PR_LABELS = {
    "confirmed": "🟢 PR sẵn sàng",
    "pending": "⏳ Đang kiểm tra PR",
    "none": "🟡 Chờ xác minh",
    "waiting": "🟡 Chờ Like xác minh",
    "checking": "🔵 PR đang kiểm tra",
    "failed": "🟡 Chờ thử xác minh lại",
    "on_site": "🔴 Còn gắn trên website PR",
    "taken": "🔴 Thuộc API key khác hoặc bị khóa",
    "invalid": "🔴 Tên IG không hợp lệ",
    "limit_reached": "🔴 API key đã đủ tài khoản",
    "not_linked": "🟡 Chưa liên kết PR",
    "auth_expired": "🔴 Cần cookie mới để xác minh",
}


def _cookie_status_label(rec):
    if not rec or not rec.get("cookie"):
        return "▫️ Chưa có cookie"
    st = rec.get("status", "ok")
    if st == "auth_expired":
        return "❌ Cần kết nối lại / xác minh danh tính"
    if st == "rate_limited":
        return "⚠️ Giới hạn tốc độ"
    return "🟡 Cookie đã lưu · kiểm tra lại danh tính khi cần"


def _ig_queue_dashboard_text(inbox, user_id, worker_manager=None):
    state = inbox.instagram_queue(user_id)
    accounts = state["accounts"]
    saved = inbox.list_instagram_accounts(user_id)
    with_cookie = sum(1 for r in saved if r.get("cookie") and r.get("status") != "auth_expired")
    expired = sum(1 for r in saved if r.get("status") == "auth_expired")
    ready = ready_instagram_accounts(inbox, user_id, accounts)
    current = f"@{ready[0]}" if ready else "chưa có tài khoản sẵn sàng"
    is_run = bool(worker_manager and worker_manager.is_running(user_id))
    mode_map = {"follow": "➕ Follow", "like": "❤️ Like", "mixed": "🔀 Hỗn hợp"}
    mode_lbl = mode_map.get(state["mode"], state["mode"])
    lines = [
        "📷 Trung tâm Instagram",
        "──────────────",
        f"• Auto IG: {'🟢 Đang chạy' if is_run else '⚪️ Đang tắt'}",
        f"• Đội hình: {len(accounts)} tài khoản · {len(ready)} sẵn sàng trên PR",
        f"• Cookie: {with_cookie} đã lưu" + (f", {expired} hết hạn" if expired else ""),
        f"• Lượt kế tiếp: {current} ({state['issued']}/{state['quota']} đơn)",
        f"• Chế độ: {mode_lbl} · nghỉ ~{state['delay']}s",
    ]
    if is_run and worker_manager is not None:
        lines.extend(["", worker_manager.status_text(user_id)])
    else:
        lines.append("\n💡 Dùng các nút bên dưới để chạy, kiểm tra cookie hoặc dán `username|cookie|proxy` để thêm acc.")
    return "\n".join(lines), is_run, state


def _ig_accounts_page_text(inbox, user_id, page=1, per_page=10):
    state = inbox.instagram_queue(user_id)
    accounts = state["accounts"]
    saved = {r["username"]: r for r in inbox.list_instagram_accounts(user_id)}
    onboarding = inbox.instagram_onboarding(user_id)
    ordered = list(accounts) + [u for u in saved if u not in accounts]
    if not ordered:
        return "💎 Đội hình Instagram trống.\n\nHãy bấm 📥 Nhập Cookie và gửi `username|cookie|proxy` hoặc file .txt.", 1, False
    pages = max(1, (len(ordered) + per_page - 1) // per_page)
    page = max(1, min(page, pages))
    start = (page - 1) * per_page
    cookie_cnt = sum(1 for u in ordered if saved.get(u, {}).get("cookie"))
    lines = [
        f"💎 Đội hình Instagram · Trang {page}/{pages}",
        f"Tổng: {len(ordered)} tài khoản ({cookie_cnt} có cookie)",
        "──────────────",
    ]
    for uname in ordered[start:start + per_page]:
        rec = saved.get(uname)
        st = _cookie_status_label(rec)
        px = mask_proxy_url(rec.get("proxy", "")) if rec and rec.get("proxy") else "IP gốc"
        mark = "👉 " if accounts and uname == accounts[0] else "• "
        pr_state = onboarding.get(uname, ("", ""))[0]
        pr_label = f" · {IG_PR_LABELS.get(pr_state, '🟡 Chưa sẵn sàng trên PR')}" if pr_state else ""
        lines.append(f"{mark}@{uname} · {st}{pr_label} · 🌐 {px}")
    return "\n".join(lines), pages, True


def _ig_pr_summary_text(client, inbox, user_id):
    state = inbox.instagram_queue(user_id)
    accounts = state["accounts"]
    if not accounts:
        return "⚠️ Hàng chờ Instagram đang trống. Hãy thêm tài khoản trước."
    account = accounts[0]
    lines = [f"📊 Trạng thái & Hạn mức @{account}", "──────────────"]
    conf = client.confirm_instagram_accounts(usernames=[account])
    if account in (conf.get("not_linked") or []):
        phase, detail = inbox.instagram_onboarding(user_id).get(account, ("", ""))
        if phase == "confirmed":
            detail = "Chưa liên kết với API key hiện tại. Bot đang kiểm tra lại."
            inbox.set_instagram_onboarding(user_id, account, "pending", detail, 0)
        lines.append(f"• Xác minh PR: {detail or 'Chưa liên kết. Bấm Tự động xác minh để kiểm tra lại.'}")
    elif conf.get("required") is False:
        lines.append("• Xác minh PR: 🟢 Không cần xác minh")
        inbox.set_instagram_onboarding(user_id, account, "confirmed", "PR.SOCIAL không yêu cầu xác minh.", None)
    elif conf.get("accounts"):
        item = conf["accounts"][0]
        labels = {"none": "⚪️ Chưa xác minh (cần 1 Like)", "waiting": "🟡 Đang chờ Like bài xác minh",
                  "checking": "🔵 Đang kiểm tra", "failed": "🔴 Xác minh trước chưa đạt",
                  "confirmed": "🟢 Đã xác minh"}
        lines.append(f"• Xác minh PR: {labels.get(item.get('state'), item.get('state'))}")
        if item.get("post_url"):
            lines.append(f"• Bài xác minh: {item['post_url']}")
        if item.get("state") == "confirmed":
            inbox.set_instagram_onboarding(user_id, account, "confirmed", f"@{account} đã được xác minh.", None)
    lim_rows = client.get_instagram_limits(usernames=[account]).get("accounts") or []
    if lim_rows:
        for action in ("like", "follow"):
            limits = lim_rows[0].get(action)
            if limits is not None:
                hour, day = limits["hour"], limits["day"]
                lines.append(
                    f"• {action.title()}: giờ {hour['used']}/{hour['cap']} · ngày {day['used']}/{day['cap']}"
                    f" · chờ {limits.get('wait', 0)}s"
                )
    return "\n".join(lines)


def instagram_command(client, command, args, message, inbox, user_id, get_file,
                      worker_manager=None, notify=None, ig_client_factory=None, webkey=None):
    state = inbox.instagram_queue(user_id)
    accounts = state["accounts"]
    if command in {"/ig_status", "/ig_verify", "/ig_confirm", "/ig_limits"}:
        if command in {"/ig_verify", "/ig_confirm"} and args and args[0].lower() == "all":
            saved = {r["username"]: r for r in inbox.list_instagram_accounts(user_id)}
            targets = (list(accounts) + [k for k in saved if k not in accounts])[:20]
            if not targets:
                return "⚠️ Chưa có tài khoản Instagram để xác minh."
            lines = ["🛡 Tự động xác minh Instagram:"]
            for uname in targets:
                res = onboard_instagram_account(
                    client, inbox, user_id, uname, ig_client_factory=ig_client_factory
                )
                icon = "✅" if res["state"] == "confirmed" else "▫️"
                lines.append(f"• {icon} {res['message'][:165]}")
            return "\n".join(lines)
        if len(args) > 1 or (not args and not accounts):
            raise ValueError(f"Nhập {command} <username> hoặc thêm tài khoản vào hàng chờ.")
        account = instagram_names(args[0])[0] if args else accounts[0]
        if command in {"/ig_verify", "/ig_confirm"}:
            acc_rec = inbox.get_instagram_account(user_id, account)
            if acc_rec or account in accounts:
                res = onboard_instagram_account(
                    client, inbox, user_id, account, ig_client_factory=ig_client_factory
                )
                return res["message"]
        if command in {"/ig_status", "/ig_verify", "/ig_confirm"}:
            options = {"post": True} if command in {"/ig_verify", "/ig_confirm"} else {}
            result = client.confirm_instagram_accounts(usernames=[account], **options)
            if account in (result.get("not_linked") or []):
                detail = inbox.instagram_onboarding(user_id).get(account, ("", ""))[1]
                return detail or f"@{account} chưa liên kết. Gửi tên Instagram hoặc file cookie để bot tự thêm."
            rows = result["accounts"]
            if not rows:
                return f"PR.SOCIAL chưa trả trạng thái xác minh cho @{account}."
            item = rows[0]
            labels = {"none": "Cần hoàn thành Like đầu tiên", "waiting": "Đang chờ bạn Like bài xác minh",
                      "checking": "Đang được PR.SOCIAL kiểm tra", "failed": "Lần xác minh trước chưa đạt",
                      "confirmed": "Đã xác minh"}
            lines = [f"Xác minh @{account}", labels.get(item.get("state"), "Chưa rõ trạng thái")]
            if item.get("post_url"):
                lines.append(item["post_url"])
            if item.get("until"):
                lines.append(f"Hạn xác minh: {item['until']}")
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
        text, _, _ = _ig_queue_dashboard_text(inbox, user_id, worker_manager)
        return text

    if command == "/ig_accounts":
        text, _, _ = _ig_accounts_page_text(inbox, user_id, page=1, per_page=25)
        return text

    if command == "/ig_check":
        if len(args) > 1:
            raise ValueError("Dùng /ig_check [username].")
        saved = {r["username"]: r for r in inbox.list_instagram_accounts(user_id)}
        targets = [instagram_names(args[0])[0]] if args else [u for u in saved if saved[u].get("cookie")][:20]
        if not targets:
            return "⚠️ Chưa có tài khoản Instagram nào lưu cookie để kiểm tra."
        lines = ["🔍 Kết quả kiểm tra Cookie Instagram:", "──────────────"]
        ok_cnt = 0
        rejected = 0
        for uname in targets:
            rec = saved.get(uname)
            if not rec or not rec.get("cookie"):
                lines.append(f"• @{uname}: ▫️ Chưa có cookie")
                continue
            with inbox.instagram_job(user_id, uname) as claimed:
                if not claimed:
                    lines.append(f"• @{uname}: ⏳ Đang xử lý đơn. Thử kiểm tra cookie lại sau.")
                    continue
                rec = inbox.get_instagram_account(user_id, uname)
                if not rec or not rec.get("cookie"):
                    lines.append(f"• @{uname}: ▫️ Chưa có cookie")
                    continue
                factory = ig_client_factory or InstagramWebClient
                ig_cli = factory(cookie=rec["cookie"], proxy=rec["proxy"])
                try:
                    res = ig_cli.verify_auth()
                    detail = res.get("detail") or ""
                    if res.get("ok"):
                        status, icon = "ok", "🟢"
                    elif res.get("auth_expired") or res.get("identity_mismatch"):
                        status, icon = "auth_expired", "❌"
                    elif res.get("rate_limited"):
                        status, icon = "rate_limited", "⚠️"
                    else:
                        lines.append(f"• @{uname}: ⚠️ {detail}")
                        continue
                    if inbox.update_instagram_session(user_id, rec, ig_cli.cookie if status == "ok" else "",
                                                      status, "" if status == "ok" else detail):
                        ok_cnt += int(status == "ok")
                        rejected += int(status == "auth_expired")
                        lines.append(f"• @{uname}: {icon} {detail}")
                    else:
                        lines.append(f"• @{uname}: Cookie hoặc proxy đã thay đổi. Hãy kiểm tra lại.")
                finally:
                    if hasattr(ig_cli, "close"):
                        ig_cli.close()
        lines.append(f"\nTổng kết: {ok_cnt}/{len(targets)} cookie hợp lệ · {rejected} yêu cầu đăng nhập lại"
                     f" · {len(targets) - ok_cnt - rejected} chưa xác nhận.")
        return "\n".join(lines)

    if command == "/ig_add":
        if "ig_file" in message:
            raw_or_list = get_file(message["ig_file"])
        elif "ig_payload" in message:
            raw_or_list = message["ig_payload"]
        elif "ig_names" in message:
            raw_or_list = message["ig_names"]
        else:
            raw_or_list = "\n".join(args)

        raw_text = ("\n".join(raw_or_list) if isinstance(raw_or_list, list) else str(raw_or_list or "")).strip()
        if not raw_text:
            raise ValueError("Gửi `username|cookie|proxy` (mỗi acc một dòng) hoặc file .txt.")
        if not has_instagram_cookie(raw_text) and "=" not in raw_text and looks_like_proxy_batch(raw_text):
            targeted, pool = parse_proxy_lines(raw_text)
            updated, missing = inbox.set_instagram_proxies(user_id, targeted, pool, target_order=accounts)
            if updated == 0 and not missing:
                return "Chưa có tài khoản Instagram nào lưu cookie để gắn proxy. Hãy gửi `username|cookie` trước."
            msg = f"Đã tự nhận diện & cập nhật proxy cho {updated} tài khoản Instagram."
            if missing:
                msg += f" Chưa có cookie của: {', '.join('@' + u for u in missing[:10])}."
            return msg
        items = parse_ig_account_lines(raw_text) if "|" in raw_text or has_instagram_cookie(raw_text) else []
        names = [item["username"] for item in items] if items else instagram_names(raw_text)
        fresh = inbox.save_instagram_accounts(user_id, items, enroll=names)
        proxy_count = sum(bool(item.get("proxy")) for item in items)
        proxy_note = f" ({proxy_count} kèm proxy)" if proxy_count else ""
        saved = f"Đã lưu {len(items)} cookie Instagram{proxy_note}." if items else f"Đã nhận {len(names)} tên Instagram."
        return (f"{saved} Hàng chờ: +{fresh} mới.\n"
                "Bot đang tự liên kết và xác minh trên PR.SOCIAL. Xem Đội hình IG để biết trạng thái.")

    if command in {"/ig_proxy", "/ig_proxy_add"}:
        if "ig_proxy_file" in message:
            raw_proxy = get_file(message["ig_proxy_file"])
            if isinstance(raw_proxy, list):
                raw_proxy = "\n".join(raw_proxy)
        elif "ig_payload" in message:
            raw_proxy = message["ig_payload"]
        elif len(args) == 2 and "|" not in args[0] and "\n" not in " ".join(args):
            raw_proxy = f"{args[0]}|{args[1]}"
        else:
            raw_proxy = "\n".join(args)
        if not str(raw_proxy or "").strip():
            raise ValueError("Dùng /ig_proxy <username|proxy> hoặc gửi danh sách proxy / file .txt.")
        targeted, pool = parse_proxy_lines(str(raw_proxy))
        updated, missing = inbox.set_instagram_proxies(user_id, targeted, pool, target_order=accounts)
        if updated == 0 and not missing:
            return "Chưa có tài khoản Instagram nào lưu cookie để gắn proxy. Hãy /ig_add username|cookie trước."
        msg = f"Đã cập nhật proxy cho {updated} tài khoản Instagram."
        if missing:
            msg += f" Không tìm thấy cookie của: {', '.join('@' + u for u in missing[:10])}."
        return msg

    if command == "/ig_delay":
        if len(args) != 1:
            raise ValueError("Dùng /ig_delay <giây> (từ 5 đến 300 giây).")
        delay = max(5, min(300, positive_id(args[0])))
        with inbox.condition:
            state = inbox.instagram_queue(user_id)
            state["delay"] = delay
            inbox.save_instagram_queue(user_id, state)
        return f"Đã đặt thời gian nghỉ giữa hai đơn của phiên Auto IG là {delay} giây, kể cả khi đổi tài khoản."

    if command == "/ig_set":
        if len(args) not in {2, 3}:
            raise ValueError("Dùng /ig_set <follow|like|tym|mixed> <số nhiệm vụ mỗi lượt> [nghỉ_giây].")
        mode = args[0].lower()
        if mode == "tym":
            mode = "like"
        if mode not in {"follow", "like", "mixed"}:
            raise ValueError("Dùng /ig_set <follow|like|tym|mixed> <số nhiệm vụ mỗi lượt> [nghỉ_giây].")
        with inbox.condition:
            state = inbox.instagram_queue(user_id)
            if len(args) == 3:
                state["delay"] = max(5, min(300, positive_id(args[2])))
            state.update(mode=mode, quota=positive_id(args[1]), issued=0, next_action="like")
            inbox.save_instagram_queue(user_id, state)
        return (f"Đã chọn {state['mode']} với {state['quota']} nhiệm vụ mỗi tài khoản trong một lượt "
                f"(nghỉ ~{state['delay']} giây).")

    if command == "/ig_remove":
        if len(args) != 1:
            raise ValueError("Dùng /ig_remove <username|all>.")
        if args[0].lower() == "all":
            if worker_manager and worker_manager.is_running(user_id):
                worker_manager.stop(user_id)
            removed_db = inbox.remove_instagram_account(user_id, "all")
            cnt_q = len(accounts)
            state["accounts"] = []
            state["issued"] = 0
            state["assignment"] = None
            inbox.save_instagram_queue(user_id, state)
            return f"Đã xóa toàn bộ {max(cnt_q, removed_db)} tài khoản Instagram và cookie đã lưu."
        account = instagram_names(args[0])[0]
        removed_db = inbox.remove_instagram_account(user_id, account)
        in_queue = account in accounts
        if not in_queue and not removed_db:
            return "Tài khoản này không có trong hàng chờ."
        if in_queue:
            if account == accounts[0]:
                state["issued"] = 0
            accounts.remove(account)
            inbox.save_instagram_queue(user_id, state)
        return f"Đã gỡ @{account} khỏi hàng chờ và xóa cookie đã lưu."

    if command == "/ig_run":
        if len(args) > 1:
            raise ValueError("Dùng /ig_run [số_đơn].")
        max_orders = positive_id(args[0]) if args else 0
        if worker_manager is None:
            return "Bộ chạy Auto IG chưa sẵn sàng."
        return worker_manager.start(
            user_id, client, webkey, inbox, notify or (lambda _txt: None),
            max_orders=max_orders, ig_client_factory=ig_client_factory,
        )

    if command == "/ig_stop":
        if worker_manager is None:
            return "Auto IG hiện không chạy."
        return worker_manager.stop(user_id)

    if command == "/ig_auto_status":
        if worker_manager is None:
            return "Auto IG đang tắt."
        return worker_manager.status_text(user_id)

    if command == "/ig_error_log":
        usage = "Dùng /ig_error_log [số_đơn|on|off]."
        if len(args) > 1:
            raise ValueError(usage)
        if args and args[0].lower() in {"on", "off"}:
            enabled = args[0].lower() == "on"
            inbox.set_order_log_display(user_id, enabled)
            return "Đã bật tự gửi log đơn lỗi." if enabled else "Đã tắt tự gửi log đơn lỗi."
        try:
            limit = positive_id(args[0]) if args else 6
        except ValueError:
            raise ValueError(usage) from None
        return format_user_log(user_id, min(limit, 20))

    if assignment := state["assignment"]:
        remaining = int(assignment["expires"] - time.time())
        if remaining > 0:
            return f"Bạn đang giữ một đơn Instagram · còn {remaining} giây.\n\n{assignment['reply']}"
    if not accounts:
        return "Hàng chờ trống. Gửi `username|cookie|proxy` hoặc file .txt."
    if worker_manager and worker_manager.is_running(user_id):
        return "Auto IG đang chạy. Bấm Dừng Auto IG trước khi nhận đơn thủ công."
    pending = inbox.pending_instagram_reports(user_id)
    ready = [name for name in ready_instagram_accounts(inbox, user_id, accounts) if name not in pending]
    if not ready:
        if pending:
            return "Đang chờ gửi lại kết quả cho đơn trước. Bot sẽ tự gửi lại; chưa nhận thêm đơn cho tài khoản đang chờ."
        return "Chưa có tài khoản sẵn sàng trên PR.SOCIAL. Xem Đội hình IG để biết trạng thái."
    account = ready[0]
    if command == "/ig_skip_account":
        accounts.remove(account)
        accounts.append(account)
        state["issued"] = 0
        inbox.save_instagram_queue(user_id, state)
        next_account = ready[1] if len(ready) > 1 else account
        return f"Tài khoản tiếp theo là @{next_account}. Gửi /ig_next để nhận đơn."

    mode = state["mode"]
    available = {service["action"]: service["service_id"] for service in client.get_services()["services"]
                 if service["platform"] == "instagram" and service["action"] in {"like", "follow"}
                 and service["available"] > 0}
    action = state["next_action"] if mode == "mixed" else mode
    if mode == "mixed" and action not in available:
        action = "follow" if action == "like" else "like"
    if action not in available:
        return "Hiện chưa có đơn Instagram cho lựa chọn này."
    acc_rec = inbox.get_instagram_account(user_id, account) or {}
    trace = OrderTrace(
        user_id, account, mode="manual",
        proxy=acc_rec.get("proxy", ""), api_token=getattr(client, "api_token", ""),
    )
    trace.set_order(None, action)
    try:
        order, auto_res = take_and_execute_ig_order(
            client, inbox, user_id, account, available[action], action,
            ig_client_factory=ig_client_factory, trace=trace,
        )
    except PRSocialAPIError as err:
        if "pickup" not in trace.stages:
            trace.stage("pickup", ok=False, status=err.status_code, code=err.code,
                        detail=err.data.get("detail") or err.data.get("error") or str(err))
            emit_order_failure(trace)
        if err.code not in {"account_not_linked", "account_not_confirmed"}:
            raise
        inbox.set_instagram_onboarding(user_id, account, "pending", "Đang kiểm tra lại trên PR.SOCIAL.", 0)
        return f"@{account} cần kiểm tra lại liên kết hoặc xác minh. Xem Đội hình IG."
    if order is None:
        return f"@{account} đang được xử lý hoặc chờ báo kết quả. Vui lòng thử lại sau."
    order_action = order.get("action") or action

    if auto_res is not None:
        state["assignment"] = None
        state["next_action"] = "follow" if action == "like" else "like"
        state["issued"] += 1
        if state["issued"] >= state["quota"]:
            accounts.remove(account)
            accounts.append(account)
            state["issued"] = 0
        inbox.save_instagram_queue(user_id, state)

        act_label = "Like" if order_action == "like" else "Follow"
        if auto_res.get("ok"):
            if auto_res["outcome"] == "on_check":
                return (f"✅ Đã tự động {act_label} đơn #{order['id']} bằng @{account}!\n"
                        f"PR.SOCIAL đang kiểm tra để cộng thưởng (${order.get('reward')}).")
            reward = auto_res.get("reward")
            return (f"✅ Đã tự động {act_label} & xác nhận đơn #{order['id']} bằng @{account}!"
                    + (f" Thưởng ${reward}." if reward is not None else ""))
        if auto_res["outcome"] in {"report_pending", "report_failed"}:
            return f"Đã {act_label} đơn #{order['id']} bằng @{account}. {auto_res['error']}"
        release = auto_res.get("release", {})
        pr_note = "Đã báo kết quả về PR.SOCIAL." if release.get("ok") else str(release.get("error") or "")
        if auto_res["outcome"] == "broken":
            detail = f"🔗 Đơn #{order['id']} (@{account}) bị lỗi link hỏng (404). {pr_note}"
        elif auto_res["outcome"] == "auth_expired":
            detail = f"⚠️ @{account}: {auto_res['error']} (đơn #{order['id']}). {pr_note}"
        else:
            detail = f"⏭ Không thực hiện được đơn #{order['id']} (@{account}): {auto_res['error']} {pr_note}"
        log_text = emit_order_failure(trace, show_details=inbox.shows_order_logs(user_id))
        return detail + ("\n\n" + log_text if log_text else "")

    reply = order_message(order, account)
    state["assignment"] = {"id": order["id"], "account": account, "expires": time.time() + 600,
                           "reply": reply, "url": order["url"]}
    state["next_action"] = "follow" if action == "like" else "like"
    state["issued"] += 1
    if state["issued"] >= state["quota"]:
        accounts.remove(account)
        accounts.append(account)
        state["issued"] = 0
    inbox.save_instagram_queue(user_id, state)
    return reply


def reply_to(message, owner_id, client, webkey=None, inbox=None, get_file=None,
             worker_manager=None, notify=None, ig_client_factory=None):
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
        if command == "/ig_reject_credentials" or (
            command not in {"/ig_add", "/ig_proxy", "/ig_proxy_add"} and has_instagram_cookie(message["text"])
        ):
            return IG_CREDENTIAL_WARNING
        if "ig_payload" not in message and command not in {"/ig_add", "/ig_proxy", "/ig_proxy_add"} and any(len(arg) > 256 for arg in args):
            raise ValueError("Đối số quá dài. Hãy dùng tên tài khoản.")
        if webkey is not None and command not in {"/start", "/help", "/ig_stop", "/ig_auto_status", "/ig_error_log"}:
            denial = webkey.denial()
            if denial is not None:
                return denial
        ig_commands = {
            "/ig_queue", "/ig_add", "/ig_proxy", "/ig_proxy_add",
            "/ig_accounts", "/ig_check", "/ig_set", "/ig_delay",
            "/ig_remove", "/ig_skip_account", "/ig_next",
            "/ig_run", "/ig_stop", "/ig_auto_status", "/ig_error_log",
            "/ig_status", "/ig_verify", "/ig_confirm", "/ig_limits",
        }
        if inbox is not None and command in ig_commands:
            return instagram_command(
                client, command, args, message, inbox, owner_id, get_file,
                worker_manager=worker_manager, notify=notify,
                ig_client_factory=ig_client_factory, webkey=webkey,
            )
        if command == "/take" and worker_manager and worker_manager.is_running(owner_id):
            return "Auto IG đang chạy. Bấm Dừng Auto IG trước khi nhận đơn thủ công."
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
                if len(data) > 64 * 1024:
                    raise ValueError("File danh sách cần nhỏ hơn hoặc bằng 64 KB.")
        return data.decode("utf-8-sig")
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


def _menu_kw(page, activated, self_service, is_admin, inbox, user_id, worker_manager=None):
    state = inbox.instagram_queue(user_id) if activated else {}
    return menu_keyboard(
        page,
        activated,
        self_service,
        is_admin,
        ig_running=bool(worker_manager and worker_manager.is_running(user_id)),
        mode=state.get("mode", "mixed"),
        quota=int(state.get("quota", 1)),
        delay=int(state.get("delay", 15)),
        show_order_logs=page == "menu:settings" and activated and inbox.shows_order_logs(user_id),
    )


def _settings_text(state):
    mode_map = {"follow": "➕ Follow", "like": "❤️ Like", "mixed": "🔀 Hỗn hợp"}
    return (
        "⚙️ Cấu hình xoay tài khoản Instagram\n"
        "──────────────\n"
        f"• Chế độ: {mode_map.get(state['mode'], state['mode'])}\n"
        f"• Số đơn mỗi lượt: {state['quota']} đơn/tài khoản\n"
        f"• Nghỉ giữa thao tác: ~{state['delay']} giây\n\n"
        "Chạm các nút bên dưới để chỉnh nhanh:"
    )


def user_menu(message, user_id, client, webkey, inbox, action, self_service, is_admin,
              worker_manager=None, notify=None):
    activated = client is not None
    home_kb = _menu_kw("menu:home", activated, self_service, is_admin, inbox, user_id, worker_manager)
    if action == "menu:id":
        return f"🪪 Telegram ID của bạn: `{user_id}`", home_kb
    if inbox.is_blocked(user_id):
        return BLOCKED_MESSAGE, []
    if action == "menu:home":
        if activated:
            saved_accs = inbox.list_instagram_accounts(user_id)
            saved_cnt = sum(bool(r["cookie"]) for r in saved_accs)
            eligible = [r["username"] for r in saved_accs if r.get("cookie") and r.get("status") != "auth_expired"]
            ok_cnt = len(ready_instagram_accounts(inbox, user_id, eligible))
            is_run = bool(worker_manager and worker_manager.is_running(user_id))
            run_tag = "🟢 Đang chạy Auto IG" if is_run else "⚪️ Auto IG đang tắt"
            text = (
                "✨ PR.SOCIAL · Auto Instagram\n"
                "──────────────\n"
                f"• Trạng thái: {run_tag}\n"
                f"• Cookie IG: {saved_cnt} tài khoản ({ok_cnt} sẵn sàng)\n\n"
                "Chạm nút bên dưới để chạy hoặc dán `username|cookie|proxy` trực tiếp vào chat:"
            )
        else:
            text = (
                "✨ PR.SOCIAL · Auto Instagram\n"
                "──────────────\n"
                "🔐 Hồ sơ chưa kích hoạt.\n"
                "Nhấn «🔑 Kích hoạt ngay» để xem hướng dẫn thiết lập."
            )
        return text, home_kb
    if action == "menu:help":
        return HELP, _menu_kw(action, activated, self_service, is_admin, inbox, user_id, worker_manager)
    if action == "menu:profile":
        if activated and self_service:
            saved_cnt = len(inbox.instagram_names_with_cookie(user_id))
            return (
                "🔐 Hồ sơ & Bảo mật\n"
                "──────────────\n"
                f"• Telegram ID: `{user_id}`\n"
                f"• Trạng thái: 🟢 Đã liên kết PR.SOCIAL & WebKey\n"
                f"• Cookie IG đã lưu: {saved_cnt} tài khoản\n\n"
                "Gửi `/activate <key> <token>` nếu muốn đổi thông tin, hoặc bấm «🚪 Gỡ hồ sơ» bên dưới.",
                _menu_kw("menu:profile", activated, self_service, is_admin, inbox, user_id, worker_manager),
            )
        return ACTIVATION_HELP, _menu_kw("menu:profile", activated, self_service, is_admin, inbox, user_id, worker_manager)
    if not activated:
        return ACTIVATION_HELP, home_kb

    if action == "menu:logout_ask" and self_service:
        return (
            "⚠️ Xác nhận gỡ hồ sơ?\n\n"
            "Thao tác này sẽ dừng Auto IG, xóa token PR.SOCIAL và toàn bộ cookie Instagram đã lưu trên bot.",
            _menu_kw("menu:logout_ask", activated, self_service, is_admin, inbox, user_id, worker_manager),
        )

    state = inbox.instagram_queue(user_id)
    assignment = state["assignment"]

    if action == "menu:instagram":
        text, _, _ = _ig_queue_dashboard_text(inbox, user_id, worker_manager)
        return text, _menu_kw("menu:instagram", activated, self_service, is_admin, inbox, user_id, worker_manager)

    if action == "menu:ig_run_pick":
        return (
            "🚀 Khởi chạy Auto IG bằng Cookie\n"
            "──────────────\n"
            f"• Chế độ: {state['mode']} · {state['quota']} đơn/lượt · nghỉ ~{state['delay']}s\n\n"
            "Chọn số lượng đơn muốn bot tự động thực hiện:",
            _menu_kw("menu:ig_run_pick", activated, self_service, is_admin, inbox, user_id, worker_manager),
        )

    if run_m := re.fullmatch(r"menu:ig_run:([0-9]{1,5})", action):
        count = int(run_m[1])
        cmd_txt = "/ig_run" if count == 0 else f"/ig_run {count}"
        reply = reply_to(dict(message, text=cmd_txt), user_id, client, webkey, inbox,
                         worker_manager=worker_manager, notify=notify)
        return reply, _menu_kw("menu:instagram", activated, self_service, is_admin, inbox, user_id, worker_manager)

    if list_m := re.fullmatch(r"menu:ig_list(?::([1-9][0-9]{0,4}))?", action):
        pg = int(list_m[1] or 1)
        text, pages, has_accs = _ig_accounts_page_text(inbox, user_id, page=pg, per_page=10)
        return text, ig_list_keyboard(min(pg, pages), pages, has_accs)

    if cookie_list := re.fullmatch(r"menu:cookie:list:([1-9][0-9]{0,4})", action):
        return cookie_list_menu(inbox.instagram_names_with_cookie(user_id), int(cookie_list[1]))

    if cookie_op := re.fullmatch(r"menu:cookie:(ask|clear):([1-9][0-9]{0,4}):(\*|[a-z0-9._]{1,30})", action):
        operation, page, target = cookie_op.groups()
        scope = "tất cả cookie Instagram của bạn" if target == "*" else f"cookie của @{target}"
        if operation == "ask":
            return (f"Xác nhận xóa {scope}?\nTên tài khoản và proxy vẫn được giữ. "
                    "Auto IG sẽ bỏ qua tài khoản không còn cookie ở các đơn tiếp theo.",
                    [[button("🗑 Xác nhận xóa", f"menu:cookie:clear:{page}:{target}"),
                      button("↩️ Hủy", f"menu:cookie:list:{page}")]])
        count = inbox.clear_instagram_cookies(user_id, None if target == "*" else target)
        result = f"Đã xóa {scope} ({count} cookie)." if count else "Không còn cookie nào cần xóa."
        text, keyboard = cookie_list_menu(inbox.instagram_names_with_cookie(user_id), int(page))
        return f"{result}\n\n{text}", keyboard

    if action == "menu:ig_remove_ask":
        return (
            "🗑 Xác nhận xóa toàn bộ tài khoản Instagram?\n\n"
            "Auto IG sẽ dừng và toàn bộ cookie + proxy Instagram đã lưu sẽ bị xóa khỏi bot.",
            ig_remove_confirm_keyboard(),
        )

    if action == "menu:ig_remove_confirm":
        reply = reply_to(dict(message, text="/ig_remove all"), user_id, client, webkey, inbox,
                         worker_manager=worker_manager, notify=notify)
        return reply, _menu_kw("menu:instagram", activated, self_service, is_admin, inbox, user_id, worker_manager)

    if action == "menu:ig_pr":
        try:
            text = _ig_pr_summary_text(client, inbox, user_id)
        except PRSocialAPIError as err:
            text = PR_ERRORS.get(err.code, "PR.SOCIAL đang không thể xử lý yêu cầu.")
        return text, ig_pr_keyboard()

    if paged := parse_paged_menu_action(action):
        kind, plat, pg = paged
        plat_filter = None if plat in {"", "all"} else plat
        try:
            text, pages = _format_paged_list(client, kind, platform=plat_filter, page=pg)
        except PRSocialAPIError as err:
            text = PR_ERRORS.get(err.code, "PR.SOCIAL đang không thể xử lý yêu cầu.")
            pages = 1
        return text, paged_list_keyboard(kind, plat, min(pg, pages), pages)

    if action == "menu:import":
        return (
            "📥 Nhập Cookie & Proxy Instagram\n"
            "──────────────\n"
            "Dán tin nhắn hoặc gửi file `.txt` UTF-8 (mỗi dòng 1 mục):\n"
            "• Cookie: `username|cookie` hoặc `username|cookie|proxy`\n"
            "• Proxy: `username|proxy`, `ip:port:user:pass`, `socks5://...`\n"
            "• Xóa proxy: `username|clear`\n\n"
            "🔒 Bot tự xóa tin nhắn chứa cookie/proxy, tự liên kết và xác minh trên PR.SOCIAL.",
            _menu_kw("menu:import", activated, self_service, is_admin, inbox, user_id, worker_manager),
        )

    if action == "menu:proxy":
        return (
            "🌐 Gắn Proxy cho Instagram\n"
            "──────────────\n"
            "Gửi tin nhắn hoặc file `.txt` theo dạng:\n"
            "• `username|proxy` — gắn riêng cho từng acc\n"
            "• mỗi dòng 1 proxy (`ip:port`, `ip:port:user:pass`, `socks5://...`) — chia đều cho các acc\n"
            "• `username|clear` — xóa proxy của acc",
            _menu_kw("menu:proxy", activated, self_service, is_admin, inbox, user_id, worker_manager),
        )

    if action == "menu:settings":
        return _settings_text(state), _menu_kw("menu:settings", activated, self_service, is_admin, inbox, user_id, worker_manager)

    command = MENU_COMMANDS.get(action)
    ig_pages = {"menu:next", "menu:skip_account", "menu:status", "menu:limits", "menu:verify",
                "menu:ig_verify_all", "menu:ig_accounts", "menu:ig_services", "menu:ig_check",
                "menu:ig_run", "menu:ig_stop", "menu:ig_auto_status", "menu:ig_error_log"}
    page = "menu:instagram" if action in ig_pages else "menu:home"

    if action in {"menu:log:on", "menu:log:off"}:
        command, page = f"/ig_error_log {action.rsplit(':', 1)[1]}", "menu:settings"
    elif mode := re.fullmatch(r"menu:mode:(follow|like|mixed)", action):
        command, page = f"/ig_set {mode[1]} {state['quota']} {state['delay']}", "menu:settings"
    elif quota := re.fullmatch(r"menu:quota:(1|2|3|5|10)", action):
        command, page = f"/ig_set {state['mode']} {quota[1]} {state['delay']}", "menu:settings"
    elif delay_m := re.fullmatch(r"menu:delay:(5|10|15|30)", action):
        command, page = f"/ig_delay {delay_m[1]}", "menu:settings"
    elif finish := re.fullmatch(r"menu:order:(done|skip|broken):([0-9]{1,19}):([0-9]{1,16})", action):
        current = f"{assignment['id']}:{int(assignment['expires'] * 1000)}" if assignment else ""
        if not assignment or assignment["expires"] <= time.time() or current != f"{finish[2]}:{finish[3]}":
            return (
                "⚠️ Nút này thuộc một đơn đã hết hạn hoặc không còn được giữ.",
                _menu_kw("menu:instagram", True, self_service, is_admin, inbox, user_id, worker_manager),
            )
        command, page = f"/{finish[1]} {assignment['id']} {assignment['account']}", "menu:instagram"

    if command is None:
        return "Mở lại menu để tiếp tục.", home_kb

    reply = reply_to(dict(message, text=command), user_id, client, webkey, inbox,
                     worker_manager=worker_manager, notify=notify)
    if page == "menu:settings":
        new_state = inbox.instagram_queue(user_id)
        return _settings_text(new_state), _menu_kw("menu:settings", activated, self_service, is_admin, inbox, user_id, worker_manager)
    if action in {"menu:ig_auto_status", "menu:ig_stop"}:
        return reply, ig_status_keyboard(bool(worker_manager and worker_manager.is_running(user_id)))
    if action == "menu:next":
        assignment = inbox.instagram_queue(user_id)["assignment"]
        if reply and assignment and assignment["reply"] in reply:
            return reply, order_buttons(assignment)
        return reply, auto_next_keyboard()
    return reply, _menu_kw(page, activated, self_service, is_admin, inbox, user_id, worker_manager)


def _make_notifier(token, user_id):
    def _notify(text):
        with requests.Session() as notify_session:
            send_reply(notify_session, token, {"chat": {"id": user_id}}, text)
    return _notify


def _resume_instagram_report(inbox, client, user_id, report):
    account, order_id, operation, key_scope, expires = report
    with inbox.instagram_job(user_id, account) as claimed:
        if not claimed:
            inbox.finish_instagram_report(user_id, account, order_id, int(time.time()) + 5)
            return None
        if not inbox.has_instagram_report(user_id, account, order_id):
            return None
        result = settle_instagram_report(client, inbox, user_id, *report)
    outcome = result["outcome"]
    if outcome == "report_pending":
        return None
    if outcome == "report_failed":
        trace = OrderTrace(user_id, account, mode="auto")
        trace.set_order(order_id)
        trace.stage("report", ok=False, code="report_failed", detail=result["error"])
        emit_order_failure(trace)
        return f"⚠️ Đơn #{order_id} (@{account}): {result['error']}"
    verdict = {
        "on_check": "đã gửi lại thành công; PR.SOCIAL đang kiểm tra.",
        "approved": "đã được PR.SOCIAL xác nhận.",
        "released": "đã báo trả đơn về PR.SOCIAL.",
    }
    return f"✅ Đơn #{order_id} (@{account}) {verdict[outcome]}"


def broadcast_to_users(session, token, recipients, text):
    sent = 0
    for user_id in sorted(recipients):
        payload = {"chat_id": user_id, "text": "📣 Thông báo từ quản trị bot\n\n" + text,
                   "link_preview_options": {"is_disabled": True}}
        for attempt in range(2):
            try:
                telegram(session, token, "sendMessage", **payload)
                sent += 1
                break
            except TelegramError as err:
                if err.code != 429 or attempt:
                    break
                time.sleep(max(1, int(err.retry_after or 5)))
        time.sleep(0.05)
    return sent


def handle_admin(inbox, users, session, token, admin_id, user_id, update_id, message, action):
    parts = message["text"].split(maxsplit=1)
    command = parts[0].split("@", 1)[0].lower()
    argument = parts[1].strip() if len(parts) == 2 else ""
    back = [[button("🛠 Quản trị", "admin:home")]]
    if command == "/admin_deputy":
        if user_id != admin_id:
            return "Chỉ quản trị viên được chỉ định hoặc thu hồi quyền phó quản trị viên.", back
        if re.fullmatch(r"[1-9][0-9]{0,15}", argument):
            deputy_id = int(argument)
        elif argument.lower() == "off":
            deputy_id = None
        else:
            return admin_screen(inbox, set(users.copy()), admin_id, "admin:deputy", user_id)
        if not inbox.set_deputy_admin(user_id, admin_id, deputy_id):
            return "Không thể cấp quyền cho chính quản trị viên hoặc Telegram ID đang bị khóa.", back
        return (f"Đã chỉ định Telegram ID {deputy_id} làm phó quản trị viên."
                if deputy_id else "Đã thu hồi quyền phó quản trị viên."), back
    if command == "/broadcast":
        if not argument:
            return admin_screen(inbox, set(users.copy()), admin_id, "admin:broadcast", user_id)
        if len(argument.encode("utf-16-le")) // 2 > 3500:
            return "Nội dung thông báo phải có từ 1 đến 3500 ký tự.", back
        inbox.save_broadcast(user_id, update_id, argument)
        recipients = set(users.copy()) - inbox.blocked_users()
        return (
            f"📣 Xem trước · {len(recipients)} hồ sơ đang hoạt động\n\n{argument}",
            [[button("✅ Xác nhận gửi", f"admin:broadcast:send:{update_id}"),
              button("↩️ Hủy", f"admin:broadcast:cancel:{update_id}")]],
        )

    if confirm := re.fullmatch(r"admin:broadcast:(send|cancel):([0-9]{1,19})", action):
        body = inbox.take_broadcast(user_id, int(confirm[2]), admin_id)
        if body is None:
            return "Bản xem trước này đã hết hiệu lực.", back
        if confirm[1] == "cancel":
            return "Đã hủy thông báo.", back
        recipients = set(users.copy()) - inbox.blocked_users()
        sent = broadcast_to_users(session, token, recipients, body)
        return f"📣 Đã gửi: {sent}/{len(recipients)} · Không gửi được: {len(recipients) - sent}.", back
    return admin_screen(inbox, set(users.copy()), admin_id, action, user_id)


def process_users(inbox, token, users, self_service_url=None, admin_id=None, worker_manager=None):
    with requests.Session() as session:
        while (job := inbox.take(users)) is not None:
            update_id, user_id, message = job
            client, webkey = users.get(user_id, (None, None))
            if update_id is None and "ig_report" in message:
                report = message["ig_report"]
                try:
                    if client is not None:
                        reply = _resume_instagram_report(inbox, client, user_id, report)
                        send_reply(session, token, {"chat": {"id": user_id}}, reply)
                except Exception:
                    inbox.finish_instagram_report(user_id, *report[:2], int(time.time()) + 10)
                    print("Lỗi khi gửi lại kết quả đơn Instagram.", flush=True)
                finally:
                    inbox.finish(update_id, user_id)
                continue
            if update_id is None:
                account = message["ig_onboarding"]
                try:
                    if client is None:
                        continue
                    if webkey is not None and (denial := webkey.denial()) is not None:
                        inbox.set_instagram_onboarding(user_id, account, "pending", denial, 300)
                        continue
                    before = inbox.instagram_onboarding(user_id).get(account, ("", ""))[0]
                    result = onboard_instagram_account(client, inbox, user_id, account)
                    inbox.defer_instagram_onboarding(user_id, 3)
                    if result["state"] != before and result["state"] in {
                        "confirmed", "checking", "waiting", "on_site", "taken", "invalid", "limit_reached", "auth_expired",
                    }:
                        send_reply(session, token, {"chat": {"id": user_id}}, "🛡 " + result["message"])
                except Exception:
                    inbox.set_instagram_onboarding(user_id, account, "error", "Chưa kiểm tra được; bot sẽ thử lại.", 60)
                    print("Lỗi khi kiểm tra tài khoản Instagram đang chờ xác minh.", flush=True)
                finally:
                    inbox.finish(update_id, user_id)
                continue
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
                is_admin = inbox.is_admin(user_id, admin_id)
                if command in {"/admin", "/admin_deputy", "/broadcast"} or action == "menu:admin":
                    if not is_admin or message["chat"]["id"] != user_id:
                        send_reply(session, token, message, "Bảng điều khiển dành cho quản trị viên.")
                        continue
                    admin_action = admin_callback["data"] if admin_callback else "admin:home"
                    text, keyboard = handle_admin(inbox, users, session, token, admin_id, user_id, update_id, message, admin_action)
                    send_reply(session, token, message, text, keyboard=keyboard,
                               edit_id=callback["message_id"] if callback else None)
                    continue
                if self_service_url and (command == "/logout" or action == "menu:logout_confirm"):
                    if worker_manager is not None:
                        worker_manager.stop(user_id)
                    inbox.delete_profile(user_id)
                    popped = users.pop(user_id, None)
                    if popped is not None and popped[0] is not None:
                        popped[0].session.close()
                    logout_msg = "🚪 Đã gỡ thông tin xác thực và xóa dữ liệu tài khoản khỏi bot."
                    if menu_callback:
                        kb = menu_keyboard("menu:home", False, True, is_admin)
                        send_reply(session, token, message, logout_msg, keyboard=kb, edit_id=menu_callback["message_id"])
                    else:
                        send_reply(session, token, message, logout_msg)
                    continue
                if menu_callback or command in {"/start", "/menu"}:
                    text, keyboard = user_menu(
                        message, user_id, client, webkey, inbox, action,
                        bool(self_service_url), is_admin,
                        worker_manager=worker_manager, notify=_make_notifier(token, user_id),
                    )
                    edit_id = menu_callback["message_id"] if menu_callback and is_editable_menu_action(action) else None
                    send_reply(session, token, message, text, keyboard=keyboard, edit_id=edit_id)
                    continue
                if self_service_url and command == "/activate":
                    try:
                        deleted = telegram(session, token, "deleteMessage", chat_id=user_id,
                                           message_id=message.get("message_id"))
                    except TelegramError:
                        deleted = False
                    credentials = message.pop("activation", None)
                    if worker_manager and worker_manager.is_running(user_id):
                        reply = "Hãy dừng Auto IG trước khi đổi thông tin kích hoạt."
                    else:
                        reply = activate_user(inbox, users, user_id, credentials, self_service_url)
                    if not deleted:
                        reply += " Bạn hãy xóa tin nhắn kích hoạt trong chat."
                elif command != "/id" and inbox.is_blocked(user_id):
                    reply = BLOCKED_MESSAGE
                elif self_service_url and client is None and command != "/id":
                    reply = ACTIVATION_HELP
                else:
                    delete_id = message.pop("delete_message_id", None)
                    if delete_id:
                        try:
                            telegram(session, token, "deleteMessage", chat_id=user_id, message_id=delete_id)
                        except TelegramError:
                            pass
                    reply = reply_to(
                        message, user_id if client is not None else None, client, webkey,
                        inbox, lambda file_id: read_instagram_file(session, token, file_id),
                        worker_manager=worker_manager, notify=_make_notifier(token, user_id),
                    )
                    if self_service_url and command in {"/start", "/help"}:
                        reply += "\n\n" + ACTIVATION_HELP
                if command in {"/ig_auto_status", "/ig_run", "/ig_stop"} and reply:
                    send_reply(
                        session, token, message, reply,
                        keyboard=ig_status_keyboard(bool(worker_manager and worker_manager.is_running(user_id))),
                    )
                    continue
                if command == "/ig_next" and reply:
                    assignment = inbox.instagram_queue(user_id)["assignment"]
                    if assignment and assignment["reply"] in reply:
                        send_reply(session, token, message, reply, keyboard=order_buttons(assignment))
                        continue
                    send_reply(session, token, message, reply, keyboard=auto_next_keyboard())
                    continue
                send_reply(session, token, message, reply)
            except Exception as err:
                # Do not log raw exception bodies: they can contain credentials.
                print(f"Lỗi xử lý cập nhật Telegram #{update_id}: {type(err).__name__}.", flush=True)
                try:
                    send_reply(session, token, message, "Không xử lý được lệnh. Vui lòng thử lại.")
                except Exception as reply_err:
                    print(f"Lỗi gửi thông báo Telegram: {type(reply_err).__name__}.", flush=True)
            finally:
                inbox.finish(update_id, user_id)


def sync_bot_commands(session, token):
    commands = [
        {"command": "start", "description": "Mở bảng điều khiển Auto Instagram"},
        {"command": "ig_run", "description": "Bật Auto Instagram bằng cookie"},
        {"command": "ig_stop", "description": "Dừng Auto Instagram"},
        {"command": "ig_auto_status", "description": "Xem tiến độ Auto Instagram"},
        {"command": "ig_error_log", "description": "Xem log đơn lỗi; dùng on/off để bật/tắt tự gửi"},
        {"command": "ig_next", "description": "Chạy nhanh 1 đơn Instagram"},
        {"command": "ig_accounts", "description": "Danh sách cookie & proxy IG"},
        {"command": "ig_check", "description": "Kiểm tra cookie Instagram"},
        {"command": "help", "description": "Hướng dẫn sử dụng"},
    ]
    try:
        telegram(session, token, "setMyCommands", commands=commands)
    except TelegramError:
        pass


def poll_multiuser(session, token, users, inbox, self_service_url=None, admin_id=None):
    worker_manager = InstagramWorkerManager()
    with ThreadPoolExecutor(max_workers=4) as workers:
        running = [
            workers.submit(process_users, inbox, token, users, self_service_url, admin_id, worker_manager)
            for _ in range(4)
        ]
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
            worker_manager.stop_all()
            inbox.stop()


def open_queue(default_path):
    path = Path(os.getenv("TELEGRAM_QUEUE_DB") or default_path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return UpdateQueue(path)


def run_multiuser(token, users_path, self_service=False):
    url = os.getenv("WEBKEY_URL", "").strip()
    admin = os.getenv("TELEGRAM_ADMIN_ID", "").strip()
    if admin and not re.fullmatch(r"[1-9][0-9]{0,15}", admin):
        raise SystemExit("TELEGRAM_ADMIN_ID phải là Telegram ID dạng số nguyên dương.")
    admin_id = int(admin) if admin else None
    default_queue = Path(users_path).with_name("telegram_queue.sqlite3") if users_path else Path("bot-data/telegram_queue.sqlite3")
    users = {}
    inbox = None
    try:
        verify_endpoint(url)
        inbox = open_queue(default_queue)
        profiles = inbox.profiles() if self_service else load_users(users_path)
        for user_id, (api_token, key) in profiles.items():
            client = PRSocialClient(api_token)
            users[user_id] = (client, WebKeyGate(client.session, url, key, user_id))
        print(f"Bot nhiều người đang chạy với {len(users)} hồ sơ.", flush=True)
        with requests.Session() as session:
            sync_bot_commands(session, token)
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
    if admin and not re.fullmatch(r"[1-9][0-9]{0,15}", admin):
        raise SystemExit("TELEGRAM_ADMIN_ID phải là Telegram ID dạng số nguyên dương.")
    admin_id = int(admin) if admin else owner_id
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
        if owner_id is None:
            poll(session, token, None, client)
            return
        try:
            inbox = open_queue("bot-data/telegram_queue.sqlite3")
        except (OSError, sqlite3.Error):
            raise SystemExit("Kiểm tra đường dẫn SQLite của bot.") from None
        try:
            sync_bot_commands(session, token)
            poll_multiuser(session, token, {owner_id: (client, webkey)}, inbox, admin_id=admin_id)
        finally:
            inbox.close()
            client.session.close()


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
