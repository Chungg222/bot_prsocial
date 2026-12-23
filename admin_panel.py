"""Màn hình quản trị trong chat riêng của bot."""

import re


def button(text, data):
    return {"text": text, "callback_data": data}


def admin_screen(inbox, profile_ids, admin_id, action, actor_id=None):
    actor_id = admin_id if actor_id is None else actor_id
    deputy_id = inbox.deputy_admin_id(admin_id)
    blocked = inbox.blocked_users()
    user_ids = sorted(set(profile_ids) | blocked)
    if action == "admin:home":
        keyboard = [[button("👥 Danh sách người dùng", "admin:users:1")],
                    [button("📣 Gửi thông báo", "admin:broadcast")]]
        if actor_id == admin_id:
            keyboard.append([button("👤 Phó quản trị viên", "admin:deputy")])
        keyboard.append([button("🏠 Menu chính", "menu:home")])
        return (
            f"🛠 Quản trị Bot PR.SOCIAL\n"
            f"──────────────\n"
            f"👤 Hồ sơ đã kích hoạt: {len(profile_ids)}\n"
            f"🔒 Telegram ID đang khóa: {len(blocked)}\n"
            f"👑 Quyền của bạn: {'Quản trị viên' if actor_id == admin_id else 'Phó quản trị viên'}",
            keyboard,
        )
    back = [[button("🛠 Quản trị", "admin:home")]]
    if action == "admin:broadcast":
        return (
            "📣 Gửi đến các hồ sơ đang hoạt động (không bị khóa).\n\n"
            "Gửi /broadcast nội dung thông báo rồi bấm Xác nhận gửi ở bản xem trước.",
            back,
        )
    if action == "admin:deputy":
        if actor_id != admin_id:
            return "Chỉ quản trị viên được thay đổi phó quản trị viên.", back
        return (
            f"👤 Phó quản trị viên: {deputy_id or 'chưa chỉ định'}.\n\n"
            "Gửi /admin_deputy <Telegram ID> để chỉ định hoặc thay thế.\n"
            "Gửi /admin_deputy off để thu hồi quyền.",
            back,
        )

    notice = ""
    user_action = re.fullmatch(r"admin:(lock|unlock):([1-9][0-9]{0,15}):([1-9][0-9]{0,5})", action)
    page_action = re.fullmatch(r"admin:users:([1-9][0-9]{0,5})", action)
    if user_action:
        operation, target, page = user_action.groups()
        target = int(target)
        if target in user_ids:
            locked = operation == "lock"
            if inbox.set_blocked(target, locked, actor_id=actor_id, admin_id=admin_id):
                blocked = inbox.blocked_users()
                user_ids = sorted(set(profile_ids) | blocked)
                notice = f"{'🔒 Đã khóa' if locked else '🔓 Đã mở khóa'} Telegram ID {target}.\n\n"
            else:
                notice = "Không thể khóa hoặc mở khóa quản trị viên hay phó quản trị viên.\n\n"
    elif page_action:
        page = page_action[1]
    else:
        return "⚠️ Mở lại bảng điều khiển để tiếp tục.", [[button("🛠 Quản trị", "admin:home")]]

    page_size = 8
    pages = max(1, (len(user_ids) + page_size - 1) // page_size)
    page = min(int(page), pages)
    start = (page - 1) * page_size
    lines = [f"{notice}👥 Người dùng · Trang {page}/{pages}"]
    keyboard = []
    for user_id in user_ids[start:start + page_size]:
        if user_id == admin_id:
            lines.append(f"• 👑 {user_id} · Quản trị viên")
            continue
        if user_id == deputy_id:
            lines.append(f"• 👤 {user_id} · Phó quản trị viên")
            continue
        locked = user_id in blocked
        lines.append(f"• {'🔴' if locked else '🟢'} {user_id} · {'Đang khóa' if locked else 'Có hồ sơ'}")
        label = f"🔓 Mở khóa {user_id}" if locked else f"🔒 Khóa {user_id}"
        operation = "unlock" if locked else "lock"
        keyboard.append([button(label, f"admin:{operation}:{user_id}:{page}")])
    if not user_ids:
        lines.append("Chưa có hồ sơ người dùng.")
    navigation = []
    if page > 1:
        navigation.append(button("◀️ Trang trước", f"admin:users:{page - 1}"))
    if page < pages:
        navigation.append(button("Trang sau ▶️", f"admin:users:{page + 1}"))
    if navigation:
        keyboard.append(navigation)
    keyboard.append([button("🛠 Quản trị", "admin:home"), button("🏠 Menu chính", "menu:home")])
    return "\n".join(lines), keyboard
