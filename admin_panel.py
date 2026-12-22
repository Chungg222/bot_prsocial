"""Màn hình quản trị trong chat riêng của bot."""

import re


def button(text, data):
    return {"text": text, "callback_data": data}


def admin_screen(inbox, profile_ids, admin_id, action):
    blocked = inbox.blocked_users()
    user_ids = sorted(set(profile_ids) | blocked)
    if action == "admin:home":
        return (
            f"🛠 Quản trị Bot PR.SOCIAL\n"
            f"──────────────\n"
            f"👤 Hồ sơ đã kích hoạt: {len(profile_ids)}\n"
            f"🔒 Telegram ID đang khóa: {len(blocked)}",
            [[button("👥 Danh sách người dùng", "admin:users:1")], [button("🏠 Menu chính", "menu:home")]],
        )

    notice = ""
    user_action = re.fullmatch(r"admin:(lock|unlock):([1-9][0-9]{0,15}):([1-9][0-9]{0,5})", action)
    page_action = re.fullmatch(r"admin:users:([1-9][0-9]{0,5})", action)
    if user_action:
        operation, target, page = user_action.groups()
        target = int(target)
        if target in user_ids and target != admin_id:
            locked = operation == "lock"
            inbox.set_blocked(target, locked)
            blocked = inbox.blocked_users()
            user_ids = sorted(set(profile_ids) | blocked)
            notice = f"{'🔒 Đã khóa' if locked else '🔓 Đã mở khóa'} Telegram ID {target}.\n\n"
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
