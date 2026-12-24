"""Log chi tiết từng đơn Instagram bị lỗi — bật mặc định cho mọi người dùng bot.

Chỉ ghi dữ liệu không nhạy cảm: mã phiên, mã đơn, tài khoản, tuyến proxy dạng hash,
mã PR.SOCIAL dạng hash, bước xử lý, HTTP status và mã lỗi từ dịch vụ. Không lưu
cookie, token PR.SOCIAL, mật khẩu proxy hay nội dung tin nhắn Telegram.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

MAX_RECORDS_PER_USER = 30
MAX_DETAIL = 180

STAGE_LABELS = {
    "pickup": "Nhận đơn PR.SOCIAL",
    "ig_context": "Instagram · mở trang/target",
    "ig_action": "Instagram · gửi thao tác GraphQL",
    "report": "Báo kết quả PR.SOCIAL",
}
ERROR_STAGE_ORDER = ("pickup", "ig_context", "ig_action", "report")


def short_hash(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()[:8]


def route_tag(proxy: str) -> str:
    """Nhãn tuyến ra để so sánh hai phiên có đi chung proxy/IP hay không."""
    clean = (proxy or "").strip()
    if not clean or clean.lower() in {"none", "clear", "off", "server", "direct", "-", "goc", "gốc"}:
        return "direct"
    return "route#" + short_hash(clean)


def session_tag(user_id: int, started_at: float) -> str:
    return f"U{user_id}-" + short_hash(f"{user_id}:{started_at:.3f}")


def _clean_text(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > MAX_DETAIL:
        return text[:MAX_DETAIL - 3] + "..."
    return text


class OrderTrace:
    """Thu thập trạng thái từng bước của một đơn, theo phiên + tài khoản + mã đơn."""

    def __init__(
        self,
        user_id: int,
        account: str,
        *,
        session: str = "",
        mode: str = "auto",
        proxy: str = "",
        api_token: str = "",
    ) -> None:
        self.user_id = user_id
        self.account = account
        self.session = session or f"U{user_id}-manual"
        self.mode = mode
        self.route = route_tag(proxy)
        self.key_tag = "key#" + short_hash(api_token) if api_token else "key#unknown"
        self.order_id: Optional[int] = None
        self.action = ""
        self.target = ""
        self.identity = "unknown"
        self.stages: Dict[str, Dict[str, Any]] = {}
        self.started = time.time()

    def set_order(self, order_id: Optional[int], action: str = "", target: str = "") -> None:
        if order_id is not None:
            self.order_id = order_id
        if action:
            self.action = str(action).lower()
        if target:
            self.target = str(target)

    def stage(
        self,
        name: str,
        *,
        ok: bool,
        status: Optional[int] = None,
        code: str = "",
        detail: Any = "",
        elapsed: Optional[float] = None,
    ) -> None:
        self.stages[name] = {
            "ok": bool(ok),
            "status": status,
            "code": _clean_text(code),
            "detail": _clean_text(detail),
            "ms": int(round((elapsed or 0.0) * 1000)),
        }

    def snapshot(self) -> Dict[str, Any]:
        error_stage = next((name for name in ERROR_STAGE_ORDER if not self.stages.get(name, {}).get("ok", True)), "")
        if not error_stage:
            error_stage = "worker"
        failed = self.stages.get(error_stage, {})
        error_summary = failed.get("code") or failed.get("detail") or "Lỗi không xác định"
        return {
            "ts": int(time.time()),
            "time": datetime.fromtimestamp(self.started).strftime("%H:%M:%S"),
            "user_id": self.user_id,
            "session": self.session,
            "mode": self.mode,
            "key": self.key_tag,
            "route": self.route,
            "order_id": self.order_id,
            "account": self.account,
            "action": self.action,
            "target": self.target,
            "identity": self.identity,
            "elapsed_ms": int(round((time.time() - self.started) * 1000)),
            "error_stage": error_stage,
            "error_code": failed.get("code", ""),
            "error_summary": error_summary,
            "stages": {k: dict(v) for k, v in self.stages.items()},
        }


class OrderLogStore:
    """Lưu vài chục log lỗi gần nhất cho mỗi Telegram ID, phục vụ /ig_error_log."""

    def __init__(self, limit_per_user: int = MAX_RECORDS_PER_USER) -> None:
        self._limit = limit_per_user
        self._lock = threading.Lock()
        self._records: Dict[int, List[Dict[str, Any]]] = {}

    def add(self, record: Dict[str, Any]) -> None:
        with self._lock:
            items = self._records.setdefault(int(record["user_id"]), [])
            items.append(record)
            if len(items) > self._limit:
                del items[:-self._limit]

    def recent(self, user_id: int, limit: int = 6) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._records.get(int(user_id), []))[-max(1, min(int(limit), self._limit)):]

    def clear(self, user_id: Optional[int] = None) -> None:
        with self._lock:
            if user_id is None:
                self._records.clear()
            else:
                self._records.pop(int(user_id), None)


ORDER_LOG = OrderLogStore()
ORDER_LOG_ENABLED = True


def format_stage(name: str, info: Dict[str, Any]) -> str:
    label = STAGE_LABELS.get(name, name)
    state = "OK" if info.get("ok") else "LỖI"
    bits = []
    if info.get("status") is not None:
        bits.append(f"HTTP {info['status']}")
    if info.get("code"):
        bits.append(str(info["code"]))
    if info.get("ms") is not None:
        bits.append(f"{info['ms']}ms")
    meta = f" ({', '.join(bits)})" if bits else ""
    detail = f" · {_clean_text(info['detail'])}" if info.get("detail") else ""
    return f"• {label}: {state}{meta}{detail}"


def format_failure_message(record: Dict[str, Any]) -> str:
    action = {"like": "Like", "follow": "Follow"}.get(record.get("action", ""), record.get("action") or "?")
    order_part = f"#{record['order_id']}" if record.get("order_id") else "chưa có mã đơn"
    mode = "Auto" if record.get("mode") == "auto" else "Thủ công"
    lines = [
        f"⚠️ Log đơn lỗi {order_part} ({action} · @{record['account']})",
        f"• Phiên: {record['session']} ({mode}) · {record['time']} · {record['route']} · {record['key']}",
    ]
    if record.get("target"):
        lines[0] += f" → @{record['target']}"
    if record.get("identity") != "unknown":
        lines.append(f"• Danh tính IG (ds_user_id vs actorID): {record['identity']}")
    for name in ERROR_STAGE_ORDER:
        if name in record["stages"]:
            lines.append(format_stage(name, record["stages"][name]))
    stage = record.get("error_stage", "worker")
    label = STAGE_LABELS.get(stage, "Worker")
    lines.append(f"👉 Điểm dừng: {label} — {_clean_text(record.get('error_summary'))}")
    return "\n".join(lines)


def format_user_log(user_id: int, limit: int = 6) -> str:
    records = ORDER_LOG.recent(user_id, limit)
    if not records:
        return "Chưa có đơn lỗi nào được ghi nhận (log lỗi đơn bật mặc định cho mọi người dùng)."
    blocks = [format_failure_message(rec) for rec in reversed(records)]
    header = f"📋 Log {len(blocks)} đơn lỗi gần nhất của bạn (mới nhất trước):"
    text = header + "\n\n" + "\n────────────\n".join(blocks)
    text += "\n\nDùng /ig_error_log 10 để xem thêm."
    return text[:3500]


def emit_order_failure(trace: OrderTrace, *, notify=None) -> str:
    """Lưu, in ra log máy chủ và gửi chi tiết lỗi cho đúng người dùng của phiên."""
    record = trace.snapshot()
    if ORDER_LOG_ENABLED:
        ORDER_LOG.add(record)
        # ASCII-safe: không bao giờ làm worker chết trên console Windows (cp1258/cp1252).
        try:
            print("[ORDER_FAIL] " + json.dumps(record, ensure_ascii=True, separators=(",", ":")), flush=True)
        except (OSError, UnicodeError):
            pass
        message = format_failure_message(record)
        if notify is not None:
            try:
                notify(message)
            except Exception:
                pass
        return message
    return ""
