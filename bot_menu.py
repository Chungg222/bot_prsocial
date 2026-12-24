"""Các màn hình, bàn phím điều hướng và nút bấm tương tác trong chat Telegram."""

import re

from admin_panel import button


MENU_COMMANDS = {
    "menu:services": "/services",
    "menu:ig_services": "/services instagram",
    "menu:accounts": "/accounts",
    "menu:ig_accounts": "/accounts instagram",
    "menu:ig_check": "/ig_check",
    "menu:ig_run": "/ig_run",
    "menu:ig_stop": "/ig_stop",
    "menu:ig_auto_status": "/ig_auto_status",
    "menu:ig_error_log": "/ig_error_log",
    "menu:ig_verify_all": "/ig_verify all",
    "menu:next": "/ig_next",
    "menu:skip_account": "/ig_skip_account",
    "menu:status": "/ig_status",
    "menu:verify": "/ig_verify",
    "menu:limits": "/ig_limits",
    "menu:id": "/id",
    "menu:admin": "/admin",
}

MENU_PAGES = {
    "menu:home",
    "menu:instagram",
    "menu:ig_run_pick",
    "menu:ig_auto_status",
    "menu:ig_error_log",
    "menu:settings",
    "menu:import",
    "menu:proxy",
    "menu:ig_pr",
    "menu:ig_remove_ask",
    "menu:logout_ask",
    "menu:help",
    "menu:profile",
}

_EDITABLE_PREFIXES = (
    "menu:log:",
    "menu:mode:",
    "menu:quota:",
    "menu:delay:",
    "menu:ig_list",
    "menu:cookie:",
    "menu:services",
    "menu:accounts",
    "menu:ig_services",
    "menu:ig_accounts",
    "menu:ig_run:",
)


def is_editable_menu_action(action):
    return action in MENU_PAGES or action in {"menu:ig_stop", "menu:logout_confirm", "menu:ig_remove_confirm"} or action.startswith(_EDITABLE_PREFIXES)


def _ig_primary_row(ig_running):
    if ig_running:
        return [button("📊 Tiến độ Auto", "menu:ig_auto_status"), button("⏹ Dừng Auto IG", "menu:ig_stop")]
    return [button("🚀 Bật Auto IG", "menu:ig_run_pick"), button("▶️ Chạy 1 đơn", "menu:next")]


def menu_keyboard(page, activated, self_service, admin, *, ig_running=False, mode="mixed", quota=1, delay=15,
                  show_order_logs=False):
    home = [button("🏠 Menu chính", "menu:home")]
    instagram = [button("📷 Trung tâm IG", "menu:instagram")]
    if page == "menu:home":
        rows = (
            [
                _ig_primary_row(ig_running),
                [button("💎 Đội hình IG", "menu:ig_list:1"), button("📥 Cookie & Proxy", "menu:import")],
                [button("⚙️ Cấu hình Auto", "menu:settings"), button("📊 Dịch vụ & Acc PR", "menu:ig_pr")],
            ]
            if activated
            else []
        )
        if self_service:
            label = "🔐 Hồ sơ & Bảo mật" if activated else "🔑 Kích hoạt ngay"
            rows.append([button(label, "menu:profile"), button("📖 Hướng dẫn", "menu:help")])
        else:
            rows.append([button("📖 Hướng dẫn", "menu:help"), button("🪪 Telegram ID", "menu:id")])
        if admin:
            rows.append([button("🛠 Quản trị viên", "menu:admin")])
        return rows

    if page == "menu:instagram":
        return [
            _ig_primary_row(ig_running),
            [button("💎 Đội hình IG", "menu:ig_list:1"), button("🔍 Check Cookie", "menu:ig_check")],
            [button("📥 Cookie & Proxy", "menu:import"), button("⚙️ Cấu hình Auto", "menu:settings")],
            [button("🛡 Xác minh IG", "menu:ig_verify_all"), button("📊 Hạn mức & PR", "menu:ig_pr")],
            [button("🔄 Làm mới", "menu:instagram"), button("🏠 Menu chính", "menu:home")],
        ]

    if page == "menu:ig_run_pick":
        return [
            [button("♾ Chạy liên tục", "menu:ig_run:0")],
            [button("🎯 Chạy 10 đơn", "menu:ig_run:10"), button("🎯 Chạy 30 đơn", "menu:ig_run:30")],
            [button("🎯 Chạy 50 đơn", "menu:ig_run:50"), button("🎯 Chạy 100 đơn", "menu:ig_run:100")],
            [button("⚙️ Đổi cấu hình", "menu:settings"), button("🏠 Menu chính", "menu:home")],
        ]

    if page == "menu:settings":
        mode_labels = (("follow", "➕ Follow"), ("like", "❤️ Like"), ("mixed", "🔀 Hỗn hợp"))
        return [
            [button(f"{'✅ ' if mode == key else ''}{lbl}", f"menu:mode:{key}") for key, lbl in mode_labels],
            [button(f"{'✅ ' if quota == c else ''}{c} đơn", f"menu:quota:{c}") for c in (1, 2, 3, 5, 10)],
            [button(f"{'✅ ' if delay == s else ''}⏱ {s}s", f"menu:delay:{s}") for s in (5, 10, 15, 30)],
            [button("🔕 Tắt tự gửi log đơn lỗi", "menu:log:off") if show_order_logs else
             button("🔔 Bật tự gửi log đơn lỗi", "menu:log:on")],
            [button("🚀 Bật Auto IG", "menu:ig_run_pick"), button("🏠 Menu chính", "menu:home")],
        ]

    if page == "menu:profile" and activated and self_service:
        return [[button("🚪 Gỡ hồ sơ (Logout)", "menu:logout_ask")], home]

    if page == "menu:logout_ask":
        return [[button("⚠️ Xác nhận gỡ hồ sơ", "menu:logout_confirm"), button("↩️ Giữ lại", "menu:profile")]]

    if activated and page in {"menu:import", "menu:proxy"}:
        return [
            [button("💎 Xem đội hình IG", "menu:ig_list:1"), button("🔍 Check Cookie", "menu:ig_check")],
            [button("🗑 Xóa cookie Instagram", "menu:cookie:list:1")],
            [button("🚀 Bật Auto IG", "menu:ig_run_pick"), button("🏠 Menu chính", "menu:home")],
        ]

    if activated and page == "menu:help":
        return [instagram, home]

    return [home]


def ig_status_keyboard(ig_running):
    rows = (
        [[button("🔄 Làm mới tiến độ", "menu:ig_auto_status"), button("⏹ Dừng Auto IG", "menu:ig_stop")]]
        if ig_running
        else [[button("🚀 Bật Auto IG", "menu:ig_run_pick"), button("▶️ Chạy 1 đơn", "menu:next")]]
    )
    rows.append([button("📋 Log đơn lỗi", "menu:ig_error_log"), button("💎 Đội hình IG", "menu:ig_list:1")])
    rows.append([button("🏠 Menu chính", "menu:home")])
    return rows


def ig_list_keyboard(page, total_pages, has_accounts):
    rows = [
        [button("🔍 Check Cookie", "menu:ig_check"), button("🛡 Xác minh tất cả", "menu:ig_verify_all")],
        [button("📥 Nạp Cookie/Proxy", "menu:import"), button("⚙️ Cấu hình Auto", "menu:settings")],
    ]
    nav = []
    if page > 1:
        nav.append(button("◀️ Trước", f"menu:ig_list:{page - 1}"))
    if page < total_pages:
        nav.append(button("Sau ▶️", f"menu:ig_list:{page + 1}"))
    if nav:
        rows.append(nav)
    if has_accounts:
        rows.append([button("🗑 Xóa cookie Instagram", "menu:cookie:list:1")])
        rows.append([button("🗑 Xóa toàn bộ IG", "menu:ig_remove_ask")])
    rows.append([button("🚀 Bật Auto IG", "menu:ig_run_pick"), button("🏠 Menu chính", "menu:home")])
    return rows


def ig_remove_confirm_keyboard():
    return [[button("⚠️ Xác nhận xóa hết", "menu:ig_remove_confirm"), button("↩️ Hủy bỏ", "menu:ig_list:1")]]


def cookie_list_menu(names, page):
    back = [button("↩️ Đội hình IG", "menu:ig_list:1")]
    if not names:
        return "Không có cookie Instagram nào đã lưu trong hồ sơ của bạn.", [back]
    pages = (len(names) + 9) // 10
    page = min(page, pages)
    rows = [[button(f"@{name}", f"menu:cookie:ask:{page}:{name}")]
            for name in names[(page - 1) * 10:page * 10]]
    nav = []
    if page > 1:
        nav.append(button("◀️ Trước", f"menu:cookie:list:{page - 1}"))
    if page < pages:
        nav.append(button("Sau ▶️", f"menu:cookie:list:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.extend([[button("🗑 Xóa tất cả cookie", f"menu:cookie:ask:{page}:*")], back])
    return f"🗑 Xóa cookie Instagram · Trang {page}/{pages}\nChọn tài khoản hoặc xóa tất cả cookie của bạn.", rows


def ig_pr_keyboard():
    return [
        [button("🛡 Tự động xác minh", "menu:ig_verify_all"), button("📋 Dịch vụ IG", "menu:services:instagram:1")],
        [button("👤 Acc IG trên PR", "menu:accounts:instagram:1"), button("🔄 Cập nhật", "menu:ig_pr")],
        [button("🏠 Menu chính", "menu:home")],
    ]


def paged_list_keyboard(kind, platform, page, total_pages):
    cur = platform or "instagram"
    filters = [("IG", "instagram"), ("Tất cả", "all")]
    rows = [
        [
            button(f"{'• ' if cur == key else ''}{lbl}", f"menu:{kind}:{key}:1")
            for lbl, key in filters
        ]
    ]
    nav = []
    if page > 1:
        nav.append(button("◀️ Trang trước", f"menu:{kind}:{cur}:{page - 1}"))
    if page < total_pages:
        nav.append(button("Trang sau ▶️", f"menu:{kind}:{cur}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([button("📷 Trung tâm IG", "menu:instagram"), button("🏠 Menu chính", "menu:home")])
    return rows


def auto_next_keyboard():
    return [
        [button("▶️ Chạy tiếp 1 đơn", "menu:next"), button("🚀 Bật Auto IG", "menu:ig_run_pick")],
        [button("📷 Trung tâm IG", "menu:instagram"), button("🏠 Menu chính", "menu:home")],
    ]


def order_buttons(assignment):
    code = f"{assignment['id']}:{int(assignment['expires'] * 1000)}"
    rows = [[button("✅ Đã làm xong", f"menu:order:done:{code}")],
            [button("⏭ Bỏ qua", f"menu:order:skip:{code}"), button("🔗 Link hỏng", f"menu:order:broken:{code}")],
            [button("📷 Trung tâm IG", "menu:instagram")]]
    url = assignment.get("url", "")
    if url.startswith("https://"):
        rows.insert(0, [{"text": "↗️ Mở link nhiệm vụ", "url": url}])
    return rows


def parse_paged_menu_action(action):
    m = re.fullmatch(r"menu:(services|accounts):([a-z0-9_-]{1,20}):([1-9][0-9]{0,4})", action)
    if not m:
        return None
    kind, plat, page = m.groups()
    return kind, (None if plat == "all" else plat), int(page)
