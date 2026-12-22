"""Các màn hình và nút điều hướng trong chat Telegram."""

from admin_panel import button


MENU_COMMANDS = {
    "menu:services": "/services",
    "menu:ig_services": "/services instagram",
    "menu:accounts": "/accounts",
    "menu:ig_accounts": "/accounts instagram",
    "menu:next": "/ig_next",
    "menu:skip_account": "/ig_skip_account",
    "menu:status": "/ig_status",
    "menu:limits": "/ig_limits",
    "menu:id": "/id",
    "menu:admin": "/admin",
}

MENU_PAGES = {"menu:home", "menu:instagram", "menu:settings", "menu:import", "menu:help", "menu:profile"}


def menu_keyboard(page, activated, self_service, admin):
    home = [button("🏠 Menu chính", "menu:home")]
    instagram = [button("📷 Instagram", "menu:instagram")]
    if page == "menu:home":
        rows = [[*instagram, button("📋 Dịch vụ", "menu:services")],
                [button("👤 Tài khoản liên kết", "menu:accounts")]] if activated else []
        if self_service:
            label = "🔐 Hồ sơ bot" if activated else "🔑 Kích hoạt"
            rows.append([button(label, "menu:profile")])
        rows.append([button("ℹ️ Trợ giúp", "menu:help"), button("🪪 Telegram ID", "menu:id")])
        if admin:
            rows.append([button("🛠 Quản trị", "menu:admin")])
        return rows
    if page == "menu:instagram":
        return [[button("▶️ Nhận một đơn", "menu:next"), button("⏭ Đổi tài khoản", "menu:skip_account")],
                [button("📥 Nhập danh sách", "menu:import"), button("⚙️ Cấu hình lượt", "menu:settings")],
                [button("👤 Tài khoản IG", "menu:ig_accounts"), button("📋 Dịch vụ IG", "menu:ig_services")],
                [button("✅ Xác minh", "menu:status"), button("🕒 Hạn mức", "menu:limits")], home]
    if page == "menu:settings":
        return [[button("Follow", "menu:mode:follow"), button("Thả tim (Like)", "menu:mode:like"),
                 button("Hỗn hợp", "menu:mode:mixed")],
                [button(f"{count} đơn/lượt", f"menu:quota:{count}") for count in (1, 3, 5)], instagram, home]
    return [instagram, home] if activated and page == "menu:import" else [home]


def order_buttons(assignment):
    code = f"{assignment['id']}:{int(assignment['expires'] * 1000)}"
    rows = [[button("✅ Đã làm xong", f"menu:order:done:{code}")],
            [button("Bỏ qua", f"menu:order:skip:{code}"), button("Link hỏng", f"menu:order:broken:{code}")],
            [button("📷 Instagram", "menu:instagram")]]
    url = assignment.get("url", "")
    if url.startswith("https://"):
        rows.insert(0, [{"text": "↗ Mở link nhiệm vụ", "url": url}])
    return rows
