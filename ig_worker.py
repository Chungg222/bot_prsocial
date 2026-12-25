"""Worker tự động thực hiện nhiệm vụ Instagram bằng Cookie + Proxy qua PR.SOCIAL Worker API v1."""

from __future__ import annotations

import hashlib
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ig_engine import InstagramWebClient
from order_log import OrderTrace, emit_order_failure, session_tag
from prsocial import PRSocialAPIError, PRSocialClient
from webkey import UNAVAILABLE as WEBKEY_UNAVAILABLE


def format_duration(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}s"
    mins, rem_s = divmod(sec, 60)
    if mins < 60:
        return f"{mins}p{rem_s:02d}s"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}g{rem_m:02d}p"


def _make_ig_client(
    cookie: str,
    proxy: str = "",
    ig_client_factory: Optional[Callable[..., Any]] = None,
) -> Any:
    if ig_client_factory is not None:
        return ig_client_factory(cookie=cookie, proxy=proxy)
    return InstagramWebClient(cookie=cookie, proxy=proxy)


def _report_scope(client):
    token = getattr(client, "api_token", "")
    return hashlib.sha256(token.encode()).hexdigest() if isinstance(token, str) and token else ""


def _call_pr_stage(trace: Optional[OrderTrace], stage: str, method, *args, **kwargs):
    """Ghi lại HTTP status / mã lỗi cho một bước gọi PR.SOCIAL."""
    started = time.time()
    try:
        response = method(*args, **kwargs)
    except PRSocialAPIError as err:
        if trace is not None:
            trace.stage(stage, ok=False, status=err.status_code, code=err.code,
                        detail=err.data.get("detail") or err.data.get("error") or str(err),
                        elapsed=time.time() - started)
        raise
    except Exception as err:
        if trace is not None:
            trace.stage(stage, ok=False, status=0, code=type(err).__name__,
                        detail=str(err), elapsed=time.time() - started)
        raise
    if trace is not None:
        trace.stage(stage, ok=True, status=200,
                    detail=response.get("status") if isinstance(response, dict) else "",
                    elapsed=time.time() - started)
    return response


def settle_instagram_report(client, inbox, user_id, account, order_id, operation, key_scope, expires, *, trace=None):
    """Gửi lại kết quả PR.SOCIAL nếu cần, không lặp lại thao tác Instagram."""
    now = int(time.time())
    if key_scope != _report_scope(client):
        inbox.finish_instagram_report(user_id, account, order_id)
        if trace is not None:
            trace.stage("report", ok=False, code="key_changed", detail="API key đã thay đổi từ lúc nhận đơn.")
        return {"outcome": "report_failed", "error": "API key đã thay đổi từ lúc nhận đơn."}
    if now >= expires:
        inbox.finish_instagram_report(user_id, account, order_id)
        if trace is not None:
            trace.stage("report", ok=False, code="order_expired", detail="Đơn đã hết hạn trước khi báo cáo.")
        return {"outcome": "report_failed", "error": "Đơn đã hết hạn trước khi PR.SOCIAL xác nhận kết quả."}

    started = time.time()
    try:
        method = {"check": client.check_order, "ignore": client.ignore_order, "cancel": client.cancel_order}[operation]
        response = _call_pr_stage(trace, "report", method, order_id, account)
        if response.get("ok") is not True:
            raise PRSocialAPIError("invalid_response")
    except PRSocialAPIError as err:
        if trace is not None and not trace.stages.get("report"):
            trace.stage("report", ok=False, status=err.status_code, code=err.code,
                        detail=err.data.get("detail") or err.data.get("error") or str(err),
                        elapsed=time.time() - started)
        retryable = (
            err.status_code == 429 or err.status_code >= 500
            or err.code in {"network_error", "invalid_response", "unexpected_payload", "service_unavailable", "flood"}
        )
        if retryable:
            retry = max(2, int(err.retry_after or 10))
            inbox.finish_instagram_report(user_id, account, order_id, min(expires, int(time.time()) + retry))
            return {"outcome": "report_pending", "error": f"PR.SOCIAL chưa nhận báo cáo ({err.code}); sẽ thử lại."}
        inbox.finish_instagram_report(user_id, account, order_id)
        return {"outcome": "report_failed", "error": f"PR.SOCIAL từ chối kết quả đơn ({err.code})."}

    inbox.finish_instagram_report(user_id, account, order_id)
    if operation != "check":
        return {"ok": True, "outcome": "released"}
    return {"ok": True, "outcome": "on_check" if response.get("status") == "on_check" else "approved",
            "reward": response.get("reward"), "check_res": response}


def _report_instagram_order(client, inbox, user_id, account, order_id, operation, expires, *, trace=None):
    key_scope = _report_scope(client)
    inbox.save_instagram_report(user_id, account, order_id, operation, key_scope, expires, min(expires, int(time.time()) + 120))
    return settle_instagram_report(client, inbox, user_id, account, order_id, operation, key_scope, expires, trace=trace)


def take_and_execute_ig_order(
    client, inbox, user_id, account, service_id, action, *, ig_client_factory=None, automatic=False, trace=None,
):
    with inbox.instagram_job(user_id, account) as claimed:
        if not claimed or account in inbox.pending_instagram_reports(user_id):
            return None, None
        if automatic:
            rec = inbox.get_instagram_account(user_id, account)
            if not rec or not rec["cookie"] or rec["status"] == "auth_expired" or not ready_instagram_accounts(inbox, user_id, [account]):
                return None, None
        order = _call_pr_stage(trace, "pickup", client.get_order, service_id, account)["response"]
        result = execute_ig_order(
            client, inbox, user_id, dict(order, action=order.get("action") or action), account,
            ig_client_factory=ig_client_factory, trace=trace,
        )
        if automatic and result is None:
            _report_instagram_order(client, inbox, user_id, account, order["id"], "ignore", int(time.time()) + 600, trace=trace)
        return order, result


def _record_ig_diagnostic(trace: Optional[OrderTrace], ig_client, res: Dict[str, Any], started: float) -> None:
    """Sao chép bước/HTTP status/mã lỗi từ InstagramWebClient vào trace của đơn."""
    if trace is None:
        return
    diag = getattr(ig_client, "diagnostic", None)
    diag = diag if isinstance(diag, dict) else {}
    code = diag.get("error_code") if isinstance(diag.get("error_code"), str) else ""
    if res.get("not_found") and not code:
        code = "not_found"
    elif res.get("auth_expired") and not code:
        code = "auth_expired"
    elif res.get("rate_limited") and not code:
        code = "rate_limited"
    elif res.get("field_exception") and not code:
        code = "field_exception"
    elif res.get("network_error") and not code:
        code = "network_error"
    elif res.get("missing_like_data") and not code:
        code = "missing_like_data"
    elif res.get("missing_target_id") and not code:
        code = "missing_target_id"
    elif not res.get("ok") and not code:
        code = "ig_error"
    if isinstance(diag.get("identity"), str) and diag["identity"]:
        trace.identity = diag["identity"]
    elif isinstance(diag.get("actor_id"), str) and diag["actor_id"]:
        trace.identity = f"uid {diag['actor_id']}"
    ok = bool(res.get("ok"))
    status = diag.get("http_status") if isinstance(diag.get("http_status"), int) else None
    context_failed = not ok and diag.get("stage") == "ig_context"
    if ok:
        trace.stage("ig_context", ok=True, status=200, code="ok", elapsed=time.time() - started)
        trace.stage("ig_action", ok=True, status=status, code="ok", elapsed=time.time() - started)
    elif context_failed:
        trace.stage("ig_context", ok=False, status=status, code=code or "ig_error",
                    detail=res.get("error", ""), elapsed=time.time() - started)
    else:
        if not trace.stages.get("ig_context"):
            trace.stage("ig_context", ok=True, status=200, code="ok", elapsed=time.time() - started)
        trace.stage("ig_action", ok=False, status=status, code=code or "ig_error",
                    detail=res.get("error", ""), elapsed=time.time() - started)


def _run_instagram_action(ig_client, action, url):
    try:
        return ig_client.execute_action(action, url)
    except Exception as err:
        return {"ok": False, "error": f"Lỗi thực thi Instagram ({type(err).__name__})."}


def execute_ig_order(
    client: Any,
    inbox: Any,
    user_id: int,
    order: Dict[str, Any],
    account: str,
    *,
    ig_client_factory: Optional[Callable[..., Any]] = None,
    trace: Optional[OrderTrace] = None,
) -> Optional[Dict[str, Any]]:
    """
    Thực hiện 1 đơn Instagram bằng cookie đã lưu của `account`, sau đó báo PR.SOCIAL (/check, /cancel hoặc /ignore).
    Trả về None nếu tài khoản chưa có cookie trong DB (để fallback sang chế độ thủ công).
    """
    acc_rec = inbox.get_instagram_account(user_id, account)
    if not acc_rec or not acc_rec.get("cookie"):
        return None

    ig_client = _make_ig_client(acc_rec["cookie"], acc_rec.get("proxy", ""), ig_client_factory)

    order_id = order["id"]
    expires = int(time.time()) + 600
    action = (order.get("action") or "").strip().lower()
    if not action:
        url_low = (order.get("url") or "").lower()
        action = "like" if any(seg in url_low for seg in ("/p/", "/reel/", "/reels/", "/tv/")) else "follow"
    if trace is not None:
        trace.set_order(order_id, action)

    ig_started = time.time()
    try:
        res = _run_instagram_action(ig_client, action, order["url"])
        _record_ig_diagnostic(trace, ig_client, res, ig_started)

        if res.get("ok"):
            inbox.update_instagram_session(user_id, acc_rec, getattr(ig_client, "cookie", ""), "ok")
            report = _report_instagram_order(client, inbox, user_id, account, order_id, "check", expires, trace=trace)
            if report.get("ok") and report["reward"] is None:
                report["reward"] = order.get("reward")
            return report

        err_msg = res.get("error") or "Thao tác Instagram thất bại."
        if res.get("not_found"):
            outcome = "broken"
        elif res.get("auth_expired"):
            outcome = "auth_expired"
        elif res.get("rate_limited"):
            outcome = "rate_limited"
        elif res.get("field_exception"):
            outcome = "field_exception"
        elif res.get("network_error"):
            outcome = "network_error"
        elif res.get("missing_like_data"):
            outcome = "missing_like_data"
        elif res.get("missing_target_id"):
            outcome = "missing_target_id"
        else:
            outcome = "ignored"
        if outcome in {"auth_expired", "rate_limited"} and not inbox.update_instagram_session(
            user_id, acc_rec, "", outcome, err_msg,
        ):
            outcome = "ignored"
        operation = "cancel" if outcome == "broken" else "ignore"
        release = _report_instagram_order(client, inbox, user_id, account, order_id, operation, expires, trace=trace)
        return {"ok": False, "outcome": outcome, "action": action, "error": err_msg, "release": release}
    finally:
        if hasattr(ig_client, "close"):
            ig_client.close()


def auto_confirm_instagram_account(
    client: Any,
    inbox: Any,
    user_id: int,
    account: str,
    *,
    ig_client_factory: Optional[Callable[..., Any]] = None,
    link_missing: bool = False,
) -> Dict[str, Any]:
    """
    Xác minh tài khoản Instagram theo tài liệu PR.SOCIAL (#ig-confirm):
    1. Kiểm tra GET /accounts/confirm.
    2. Nếu state == waiting -> tự Like post_url bằng cookie.
    3. Nếu state in (none, failed) -> thử nhận 1 đơn Like đầu tiên để Like + /check,
       nếu hết đơn Like thì xin bài xác minh qua GET /accounts/confirm?post=1 rồi tự Like.
    """
    acc_rec = inbox.get_instagram_account(user_id, account)
    confirm_res = client.confirm_instagram_accounts(usernames=[account])
    if account in (confirm_res.get("not_linked") or []) and link_missing:
        linked = client.add_accounts("instagram", [account])
        reasons = {
            "on_site": "đang gắn với hồ sơ trên website PR.SOCIAL. Hãy gỡ tài khoản khỏi hồ sơ website rồi bấm Xác minh tất cả.",
            "taken": "đang thuộc API key khác hoặc bị khóa trên PR.SOCIAL.",
            "invalid": "bị PR.SOCIAL từ chối vì tên Instagram không hợp lệ.",
            "limit_reached": "chưa liên kết được vì API key đã chạm giới hạn tài khoản.",
        }
        for reason, detail in reasons.items():
            if linked.get(reason):
                return {"ok": False, "state": reason, "message": f"@{account} {detail}"}
        confirm_res = client.confirm_instagram_accounts(usernames=[account])
    if account in (confirm_res.get("not_linked") or []):
        return {
            "ok": False,
            "state": "not_linked",
            "message": f"@{account} chưa được liên kết với API key trên PR.SOCIAL.",
        }

    rows = confirm_res.get("accounts") or []
    if confirm_res.get("required") is False:
        return {"ok": True, "state": "confirmed", "message": f"@{account} đã liên kết; PR.SOCIAL không yêu cầu xác minh."}
    if not rows:
        return {"ok": False, "state": "unknown", "message": f"PR.SOCIAL chưa trả trạng thái xác minh cho @{account}."}

    item = rows[0]
    state = item.get("state", "none")
    if state == "confirmed":
        return {"ok": True, "state": "confirmed", "message": f"@{account} đã được xác minh."}

    if state == "checking":
        retry = int(item.get("retry_after") or 60)
        return {
            "ok": False,
            "state": "checking",
            "retry_after": retry,
            "message": f"@{account} đang được PR.SOCIAL kiểm tra bài xác minh (chờ ~{retry} giây).",
        }

    if not acc_rec or not acc_rec.get("cookie"):
        if state != "waiting":
            res_post = client.confirm_instagram_accounts(usernames=[account], post=True)
            rows_post = res_post.get("accounts") or []
            if rows_post:
                item = rows_post[0]
                state = item.get("state", state)
        if state == "confirmed":
            return {"ok": True, "state": "confirmed", "message": f"@{account} đã được xác minh."}
        lines = [f"Xác minh @{account} · {state}"]
        if item.get("post_url"):
            lines.append(item["post_url"])
        if item.get("until"):
            lines.append(f"Hạn xác minh: {item['until']}")
        lines.append("Gửi cookie Instagram để bot tự Like, hoặc Like bài xác minh thủ công.")
        return {"ok": False, "state": state, "retry_after": int(item.get("retry_after") or 60),
                "message": "\n".join(lines)}

    ig_client = None
    try:
        if state == "failed" and item.get("retry_after"):
            return {"ok": False, "state": "failed", "retry_after": int(item["retry_after"]),
                    "message": f"@{account} chưa đạt xác minh. Bot sẽ thử lại theo thời gian chờ của PR.SOCIAL."}
        if state in {"none", "failed"} or (state == "waiting" and not item.get("post_url")):
            like_service_id = None
            try:
                for svc in client.get_services().get("services", []):
                    if svc.get("platform") == "instagram" and svc.get("action") == "like" and int(svc.get("available") or 0) > 0:
                        like_service_id = svc["service_id"]
                        break
            except PRSocialAPIError:
                like_service_id = None

            if like_service_id is not None:
                try:
                    order = client.get_order(like_service_id, account)["response"]
                    order_res = execute_ig_order(
                        client, inbox, user_id, dict(order, action="like"), account, ig_client_factory=ig_client_factory
                    )
                    if order_res and order_res.get("ok"):
                        return {
                            "ok": True,
                            "state": "checking",
                            "retry_after": 60,
                            "message": f"Đã tự động Like đơn đầu tiên #{order['id']} cho @{account} để xác minh.",
                        }
                    if order_res and order_res["outcome"] == "report_pending":
                        return {"state": "checking", "retry_after": 60,
                                "message": f"Đã Like đơn xác minh #{order['id']} cho @{account}; đang chờ gửi kết quả PR.SOCIAL."}
                    if order_res and order_res.get("outcome") in {"auth_expired", "rate_limited"}:
                        return {
                            "ok": False,
                            "state": order_res["outcome"],
                            "message": order_res.get("error", "Cookie gặp lỗi khi xác minh."),
                        }
                except PRSocialAPIError as err:
                    if err.code == "account_not_confirmed":
                        c_info = (err.data or {}).get("confirm") or {}
                        if c_info.get("post_url"):
                            item = c_info
                            state = c_info.get("state", "waiting")
                    elif err.code not in {"empty", "flood"}:
                        return {"ok": False, "state": err.code, "message": f"Lỗi lấy đơn xác minh @{account}: {err.code}."}

            if state != "waiting" or not item.get("post_url"):
                try:
                    post_res = client.confirm_instagram_accounts(usernames=[account], post=True)
                    post_rows = post_res.get("accounts") or []
                    if post_rows:
                        item = post_rows[0]
                        state = item.get("state", state)
                except PRSocialAPIError as err:
                    return {
                        "ok": False,
                        "state": err.code,
                        "retry_after": err.retry_after or 60,
                        "message": f"Chưa lấy được bài xác minh cho @{account} ({err.code}).",
                    }

        if state == "confirmed":
            return {"ok": True, "state": "confirmed", "message": f"@{account} đã được xác minh."}
        post_url = item.get("post_url")
        if state == "waiting" and post_url:
            ig_client = _make_ig_client(acc_rec["cookie"], acc_rec.get("proxy", ""), ig_client_factory)
            like_res = ig_client.like_post(post_url)
            if like_res.get("ok"):
                inbox.update_instagram_session(user_id, acc_rec, getattr(ig_client, "cookie", ""), "ok")
                return {
                    "ok": True,
                    "state": "checking",
                    "retry_after": 60,
                    "message": f"Đã tự động Like bài xác minh cho @{account} ({post_url}). Chờ PR.SOCIAL kiểm tra.",
                }
            if like_res.get("auth_expired") or like_res.get("rate_limited"):
                state = "auth_expired" if like_res.get("auth_expired") else "rate_limited"
                detail = like_res.get("error") or ("Cookie hết hạn." if state == "auth_expired" else "Giới hạn tốc độ.")
                if not inbox.update_instagram_session(user_id, acc_rec, "", state, detail):
                    return {"state": "pending", "message": f"@{account}: phiên đã thay đổi, bot sẽ xác minh lại."}
                return {"ok": False, "state": state, "retry_after": 300, "message": detail}
            return {
                "ok": False,
                "state": "error",
                "post_url": post_url,
                "message": like_res.get("error", "Like bài xác minh thất bại."),
            }

        return {
            "ok": False,
            "state": state,
            "retry_after": int(item.get("retry_after") or 60),
            "message": f"@{account} đang ở trạng thái xác minh '{state}'.",
        }
    finally:
        if hasattr(ig_client, "close"):
            ig_client.close()


def onboard_instagram_account(client, inbox, user_id, account, *, ig_client_factory=None):
    with inbox.instagram_job(user_id, account) as claimed:
        if claimed and account not in inbox.pending_instagram_reports(user_id):
            return _onboard_instagram_account(client, inbox, user_id, account, ig_client_factory)
        state, _ = inbox.instagram_onboarding(user_id).get(account, ("pending", ""))
        detail = f"@{account} đang làm đơn hoặc chờ gửi kết quả. Bot sẽ kiểm tra lại."
        if state != "confirmed":
            inbox.set_instagram_onboarding(user_id, account, state, detail, 10)
        return {"state": state, "message": detail}


def _onboard_instagram_account(client, inbox, user_id, account, ig_client_factory):
    try:
        result = auto_confirm_instagram_account(
            client, inbox, user_id, account, link_missing=True, ig_client_factory=ig_client_factory,
        )
    except PRSocialAPIError as err:
        result = {
            "state": err.code, "retry_after": err.retry_after,
            "message": f"@{account}: PR.SOCIAL chưa xử lý được ({err.code}).",
        }
    state = result["state"]
    retry = int(result.get("retry_after") or 60)
    if state in {"confirmed", "invalid", "auth_expired", "api_token_invalid", "platform_not_allowed"}:
        delay = None
    elif state in {"on_site", "taken", "limit_reached"}:
        delay = max(retry, 900)
    else:
        delay = max(retry, 30)
    with inbox.condition:
        if state in {"auth_expired", "rate_limited"}:
            current = inbox.get_instagram_account(user_id, account)
            if not current or current["status"] != state:
                # The session write was rejected, or a new cookie arrived before this commit.
                state, delay = "pending", 0
                result = {"state": state, "message": f"@{account}: phiên đã thay đổi, bot sẽ xác minh lại."}
        inbox.set_instagram_onboarding(user_id, account, state, result["message"], delay)
    if state == "flood":
        inbox.defer_instagram_onboarding(user_id, delay)
    return result


def ready_instagram_accounts(inbox, user_id, accounts):
    onboarding = inbox.instagram_onboarding(user_id)
    return [name for name in accounts if onboarding.get(name, ("confirmed", ""))[0] == "confirmed"]


class _WorkerSession:
    def __init__(self, user_id: int, max_orders: int) -> None:
        self.user_id = user_id
        self.max_orders = max_orders
        self.stop_event = threading.Event()
        self.started_at = time.time()
        self.lock = threading.Lock()
        self.stats: Dict[str, Any] = {
            "completed": 0,
            "on_check": 0,
            "approved": 0,
            "broken": 0,
            "failed": 0,
            "deferred": 0,
            "reward": 0.0,
            "paused": {},
            "retry_at": {},
            "current_account": "",
            "last_event": "Đang khởi động...",
            "last_error": "",
            "cooldown_until": 0.0,
            "cooldown_reason": "",
        }
        self.thread: Optional[threading.Thread] = None

    def wait_between_orders(self, seconds: int) -> None:
        with self.lock:
            self.stats["cooldown_until"] = time.time() + seconds
            self.stats["cooldown_reason"] = "Nghỉ giữa hai đơn của phiên Auto IG"
        self.stop_event.wait(seconds)
        with self.lock:
            self.stats["cooldown_until"] = 0.0
            self.stats["cooldown_reason"] = ""


class InstagramWorkerManager:
    """Điều phối worker chạy nền tự động nhận & làm đơn Instagram cho từng Telegram user."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers: Dict[int, _WorkerSession] = {}

    def is_running(self, user_id: int) -> bool:
        with self._lock:
            worker = self._workers.get(user_id)
            return bool(worker and worker.thread and worker.thread.is_alive())

    def status_text(self, user_id: int) -> str:
        with self._lock:
            worker = self._workers.get(user_id)
        if not worker or not worker.thread or not worker.thread.is_alive():
            return "Auto IG đang tắt. Gửi /ig_run [số_đơn] để bắt đầu."
        with worker.lock:
            st = dict(worker.stats)
            pending_retries = {name: until for name, until in st["retry_at"].items() if until > time.time()}
            paused_cnt = len(set(st["paused"]) | pending_retries.keys())
            elapsed = format_duration(time.time() - worker.started_at)
            limit_txt = f"/{worker.max_orders}" if worker.max_orders > 0 else ""
            rem = int(st.get("cooldown_until", 0.0) - time.time())
            if rem > 0 and st.get("cooldown_reason"):
                status_line = f"{st['cooldown_reason']} (còn {rem}s)"
            else:
                status_line = st["last_event"]
            lines = [
                f"Auto IG đang chạy ({elapsed})",
                f"• Đã xử lý: {st['completed']}{limit_txt} đơn (duyệt/kiểm tra: {st['on_check'] + st['approved']} · hỏng: {st['broken']} · bỏ qua: {st['failed']})",
                f"• Đã chuyển sang gửi lại kết quả: {st['deferred']} đơn",
                f"• Thưởng dự kiến: ${st['reward']:.4f}",
                f"• Acc tạm dừng: {paused_cnt}",
                f"• Trạng thái: {status_line}",
            ]
            if st.get("last_error"):
                lines.append(f"• Lỗi gần nhất: {st['last_error']}")
                lines.append("• Chi tiết từng đơn lỗi: /ig_error_log")
            if pending_retries:
                account = min(pending_retries, key=pending_retries.get)
                lines.append(f"• Thử lại @{account} sau {format_duration(pending_retries[account] - time.time())}.")
            return "\n".join(lines)

    def start(
        self,
        user_id: int,
        client: Any,
        webkey: Any,
        inbox: Any,
        notify: Callable[[str], None],
        *,
        max_orders: int = 0,
        ig_client_factory: Optional[Callable[..., Any]] = None,
        max_consec_fail: int = 3,
    ) -> str:
        with self._lock:
            existing = self._workers.get(user_id)
            if existing and existing.thread and existing.thread.is_alive():
                return "Auto IG đang chạy rồi. Gửi /ig_stop để dừng hoặc /ig_auto_status để xem tiến độ."

            accounts_map = {item["username"]: item for item in inbox.list_instagram_accounts(user_id)}
            queue_state = inbox.instagram_queue(user_id)
            assignment = queue_state["assignment"]
            if assignment and assignment["expires"] > time.time():
                return "Bạn đang giữ một đơn thủ công. Hãy xử lý đơn đó trước khi bật Auto IG."
            usable = [
                u for u in ready_instagram_accounts(inbox, user_id, accounts_map)
                if accounts_map[u].get("cookie") and accounts_map[u].get("status") != "auth_expired"
            ]
            if not usable:
                if accounts_map:
                    return "Chưa có tài khoản sẵn sàng. Xem trạng thái liên kết, xác minh và cookie trong Đội hình IG."
                return "Chưa có tài khoản Instagram kèm cookie. Gửi /ig_add username|cookie|proxy hoặc file .txt."

            worker = _WorkerSession(user_id, max(0, int(max_orders)))
            thread = threading.Thread(
                target=self._run_loop,
                args=(worker, client, webkey, inbox, notify, ig_client_factory, max_consec_fail),
                name=f"ig-worker-{user_id}",
                daemon=True,
            )
            worker.thread = thread
            self._workers[user_id] = worker
            thread.start()
            limit_note = f" (tối đa {max_orders} đơn)" if max_orders > 0 else " (chạy liên tục đến khi bấm /ig_stop)"
            return (
                f"🚀 Đã bật Auto IG: một phiên cho {len(usable)} tài khoản Instagram{limit_note}.\n"
                f"Chế độ: {queue_state['mode']} · {queue_state['quota']} đơn/lượt · nghỉ ~{queue_state['delay']}s.\n"
                "Dùng /ig_auto_status để xem tiến độ, /ig_stop để dừng."
            )

    def stop(self, user_id: int) -> str:
        with self._lock:
            worker = self._workers.get(user_id)
        if not worker or not worker.thread or not worker.thread.is_alive():
            return "Auto IG hiện không chạy."
        worker.stop_event.set()
        return "⏹ Đã gửi lệnh dừng Auto IG. Bot sẽ kết thúc sau thao tác hiện tại."

    def stop_all(self, timeout: float = 5.0) -> None:
        with self._lock:
            workers = list(self._workers.values())
        for worker in workers:
            worker.stop_event.set()
        deadline = time.monotonic() + timeout
        for worker in workers:
            if worker.thread and worker.thread.is_alive():
                remaining = max(0.1, deadline - time.monotonic())
                worker.thread.join(timeout=remaining)

    def _create_thread_client(self, client: Any) -> Tuple[Any, bool]:
        if type(client) is PRSocialClient and getattr(client, "api_token", ""):
            program_header = client.session.headers.get("X-PR-Program")
            return PRSocialClient(
                client.api_token,
                base_url=client.base_url,
                timeout=client.timeout,
                program_header=program_header,
            ), True
        return client, False

    def _sync_initial_limits(
        self,
        worker_client: Any,
        usernames: List[str],
        action_cooldowns: Dict[Tuple[str, str], float],
    ) -> None:
        now = time.time()
        for start in range(0, len(usernames), 500):
            chunk = usernames[start:start + 500]
            try:
                res = worker_client.get_instagram_limits(usernames=chunk)
                rows = res.get("accounts") if isinstance(res, dict) else None
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    uname = (row.get("username") or "").strip().lower()
                    if not uname:
                        continue
                    for act in ("like", "follow"):
                        info = row.get(act)
                        if isinstance(info, dict):
                            wait = int(info.get("wait") or 0)
                            if wait > 0:
                                action_cooldowns[(uname, act)] = max(action_cooldowns.get((uname, act), 0.0), now + wait)
            except PRSocialAPIError:
                break

    def _run_loop(
        self,
        worker: _WorkerSession,
        parent_client: Any,
        webkey: Any,
        inbox: Any,
        notify: Callable[[str], None],
        ig_client_factory: Optional[Callable[..., Any]],
        max_consec_fail: int,
    ) -> None:
        worker_client, owns_pr_client = self._create_thread_client(parent_client)
        account_cooldowns: Dict[str, float] = {}
        action_cooldowns: Dict[Tuple[str, str], float] = {}
        service_empty_until: Dict[str, float] = {}
        consec_fails: Dict[str, int] = {}
        paused_accounts: Dict[str, str] = {}
        services_cache: Dict[str, int] = {}
        services_delay: Dict[str, int] = {}
        services_ts = 0.0
        stop_reason = "Đã dừng theo yêu cầu."
        session_id = session_tag(worker.user_id, worker.started_at)

        try:
            with inbox.condition:
                accounts_map = {item["username"]: item for item in inbox.list_instagram_accounts(worker.user_id)}
                queue_state = inbox.instagram_queue(worker.user_id)
                # Older profiles can have saved cookies without a corresponding queue entry.
                queue_state["accounts"].extend(u for u in accounts_map if u not in queue_state["accounts"])
                queue_state["issued"] = 0
                inbox.save_instagram_queue(worker.user_id, queue_state)
            initial_names = ready_instagram_accounts(inbox, worker.user_id, [
                u for u in queue_state.get("accounts", [])
                if u in accounts_map and accounts_map[u].get("cookie") and accounts_map[u].get("status") != "auth_expired"
            ])

            while not worker.stop_event.is_set():
                if worker.max_orders > 0 and worker.stats["completed"] + worker.stats["deferred"] >= worker.max_orders:
                    stop_reason = f"Đã thao tác Instagram cho {worker.max_orders} đơn. Các báo cáo lỗi tạm thời sẽ được gửi lại."
                    break

                if inbox.is_blocked(worker.user_id):
                    stop_reason = "Telegram ID đã bị quản trị viên khóa."
                    break

                if webkey is not None:
                    denial = webkey.denial()
                    if denial == WEBKEY_UNAVAILABLE:
                        wait = max(1, webkey.next_check - time.monotonic())
                        with worker.lock:
                            worker.stats["cooldown_until"] = time.time() + wait
                            worker.stats["cooldown_reason"] = "Chờ xác thực lại WebKey"
                        worker.stop_event.wait(wait)
                        continue
                    if denial is not None:
                        stop_reason = denial
                        break

                if initial_names:
                    self._sync_initial_limits(worker_client, initial_names, action_cooldowns)
                    initial_names = []
                now = time.time()
                with inbox.condition:
                    state = inbox.instagram_queue(worker.user_id)
                    usable = inbox.usable_instagram_names(worker.user_id)
                ordered = [u for u in state["accounts"] if u in usable and u not in paused_accounts]

                if not ordered:
                    stop_reason = "Không còn tài khoản Instagram sẵn sàng. Xem Đội hình IG."
                    break

                # Cache danh sách dịch vụ Instagram 30 giây để tránh vượt rate limit 60 req/phút
                if now - services_ts >= 30 or not services_cache:
                    try:
                        svc_res = worker_client.get_services()
                        services_cache = {}
                        services_delay = {}
                        for svc in svc_res.get("services") or []:
                            if svc.get("platform") == "instagram" and svc.get("action") in {"like", "follow"} and int(svc.get("available") or 0) > 0:
                                act = svc["action"]
                                services_cache[act] = svc["service_id"]
                                services_delay[act] = int(svc.get("delay") or 15)
                        services_ts = now
                    except PRSocialAPIError as err:
                        if err.code in {"api_token_invalid", "platform_not_allowed"}:
                            stop_reason = f"Dừng Auto IG: {err.code}."
                            break
                        wait = max(5, min(60, int(err.retry_after or 10)))
                        worker.stop_event.wait(wait)
                        continue

                mode = state.get("mode", "mixed")
                desired_actions = (
                    [state.get("next_action", "like"), "follow" if state.get("next_action", "like") == "like" else "like"]
                    if mode == "mixed"
                    else [mode]
                )
                ready_actions = [a for a in desired_actions if a in services_cache and service_empty_until.get(a, 0.0) <= now]
                pending_reports = inbox.pending_instagram_reports(worker.user_id)

                picked: Optional[Tuple[str, str, int]] = None
                earliest_ready = now + 60.0
                if ready_actions:
                    for uname in ordered:
                        if uname in pending_reports:
                            earliest_ready = min(earliest_ready, now + 5)
                            continue
                        acc_wait = account_cooldowns.get(uname, 0.0)
                        if acc_wait > now:
                            earliest_ready = min(earliest_ready, acc_wait)
                            continue
                        for act in ready_actions:
                            pair_wait = action_cooldowns.get((uname, act), 0.0)
                            if pair_wait <= now:
                                picked = (uname, act, services_cache[act])
                                break
                            earliest_ready = min(earliest_ready, pair_wait)
                        if picked is not None:
                            break
                else:
                    for act in desired_actions:
                        if act in service_empty_until and service_empty_until[act] > now:
                            earliest_ready = min(earliest_ready, service_empty_until[act])

                if picked is None:
                    sleep_sec = max(3.0, min(60.0, earliest_ready - now))
                    with worker.lock:
                        reason = worker.stats.get("cooldown_reason") or (
                            "Chờ gửi lại kết quả PR.SOCIAL" if pending_reports else "Chờ nhịp/cooldown"
                        )
                        worker.stats["cooldown_until"] = now + sleep_sec
                        worker.stats["cooldown_reason"] = reason
                        worker.stats["last_event"] = f"{reason} (~{int(sleep_sec)}s)"
                    worker.stop_event.wait(sleep_sec)
                    with worker.lock:
                        worker.stats["cooldown_until"] = 0.0
                        worker.stats["cooldown_reason"] = ""
                    continue

                account, action, service_id = picked
                with worker.lock:
                    worker.stats["current_account"] = account
                    worker.stats["cooldown_until"] = 0.0
                    worker.stats["cooldown_reason"] = ""
                    worker.stats["last_event"] = f"Đang lấy đơn {action} cho @{account}"

                trace = OrderTrace(
                    worker.user_id, account, session=session_id, mode="auto",
                    proxy=(accounts_map.get(account) or {}).get("proxy", ""),
                    api_token=getattr(worker_client, "api_token", ""),
                )
                trace.set_order(None, action)
                try:
                    order, res = take_and_execute_ig_order(
                        worker_client, inbox, worker.user_id, account, service_id, action,
                        ig_client_factory=ig_client_factory, automatic=True, trace=trace,
                    )
                except PRSocialAPIError as err:
                    trace.set_order(None, action)
                    if "pickup" not in trace.stages:
                        trace.stage("pickup", ok=False, status=err.status_code, code=err.code,
                                    detail=err.data.get("detail") or err.data.get("error") or str(err))
                    emit_order_failure(trace, show_details=inbox.shows_order_logs(worker.user_id), notify=notify)
                    retry = int(err.retry_after or 60)
                    if err.code in {"api_token_invalid", "platform_not_allowed"}:
                        stop_reason = f"Dừng Auto IG: {err.code}."
                        break
                    if err.code in {"account_not_confirmed", "account_not_linked"}:
                        detail = f"@{account} cần kiểm tra lại liên kết hoặc xác minh trên PR.SOCIAL."
                        if not inbox.set_instagram_onboarding(worker.user_id, account, "pending", detail, max(0, retry)):
                            paused_accounts[account] = detail
                        with worker.lock:
                            worker.stats["last_error"] = detail
                            worker.stats["last_event"] = detail
                        continue
                    if err.code in {"account_limit", "account_paused"}:
                        action_cooldowns[(account, action)] = time.time() + max(15, retry)
                        with worker.lock:
                            worker.stats["cooldown_reason"] = f"@{account} chạm hạn mức {action}"
                        continue
                    if err.code == "empty":
                        action_cooldowns[(account, action)] = time.time() + max(15, retry)
                        service_empty_until[action] = time.time() + min(30, max(5, retry // 2))
                        services_ts = 0.0
                        with worker.lock:
                            worker.stats["cooldown_reason"] = f"Tạm hết đơn IG ({action}) trên PR.SOCIAL"
                        continue
                    if err.code == "flood":
                        until = time.time() + max(5, retry)
                        with worker.lock:
                            worker.stats["cooldown_until"] = until
                            worker.stats["cooldown_reason"] = "PR.SOCIAL báo giới hạn tần suất (flood)"
                        if err.status_code == 429:
                            worker.stop_event.wait(max(5, retry))
                        else:
                            account_cooldowns[account] = until
                        continue
                    if err.code == "account_check_failed":
                        paused_accounts[account] = err.code
                        continue
                    if err.code == "account_check_pending":
                        account_cooldowns[account] = time.time() + 120
                        with worker.lock:
                            worker.stats["cooldown_reason"] = f"Chờ PR.SOCIAL kiểm tra hồ sơ @{account}"
                        continue
                    if err.code == "service_id_invalid":
                        services_ts = 0.0
                        continue
                    with worker.lock:
                        worker.stats["last_error"] = f"Chưa lấy được đơn cho @{account}: PR.SOCIAL báo {err.code}."
                        worker.stats["last_event"] = worker.stats["last_error"]
                    worker.stop_event.wait(max(5, int(err.retry_after or 5)))
                    continue

                if order is None:
                    # A concurrent check may briefly hold the profile. Keep the current turn.
                    worker.stop_event.wait(5)
                    continue
                if not res:
                    paused_accounts[account] = "Thiếu cookie"
                    trace.stage("ig_context", ok=False, code="missing_cookie", detail="Không có cookie Instagram cho tài khoản này.")
                    emit_order_failure(trace, show_details=inbox.shows_order_logs(worker.user_id), notify=notify)
                    continue
                if not res.get("ok"):
                    emit_order_failure(trace, show_details=inbox.shows_order_logs(worker.user_id), notify=notify)

                warning = None
                with worker.lock:
                    if res.get("ok"):
                        worker.stats["completed"] += 1
                        consec_fails[account] = 0
                        if res["outcome"] == "on_check":
                            worker.stats["on_check"] += 1
                        else:
                            worker.stats["approved"] += 1
                        worker.stats["reward"] += float(res.get("reward") or order.get("reward") or 0.0)
                        worker.stats["last_event"] = f"OK #{order['id']} ({action}) @ {account}"
                        worker.stats["last_error"] = ""
                    elif res["outcome"] in {"report_pending", "report_failed"}:
                        if res["outcome"] == "report_pending":
                            worker.stats["deferred"] += 1
                        else:
                            worker.stats["failed"] += 1
                        worker.stats["last_event"] = f"Đã thao tác #{order['id']} · {res['error']}"
                        worker.stats["last_error"] = res["error"]
                    elif res["outcome"] == "broken":
                        worker.stats["broken"] += 1
                        detail = str(res.get("error") or "404").strip()[:70]
                        worker.stats["last_event"] = f"Link hỏng #{order['id']} ({action}) @ {account}"
                        worker.stats["last_error"] = f"#{order['id']} ({action}) @{account}: {detail}"
                    else:
                        worker.stats["failed"] += 1
                        detail = str(res.get("error") or res["outcome"]).strip()[:160]
                        worker.stats["last_event"] = f"Lỗi @{account}: {detail[:55]}"
                        worker.stats["last_error"] = f"#{order['id']} ({action}) @{account}: {detail}"
                        if res["outcome"] == "field_exception":
                            action_cooldowns[(account, action)] = time.time() + 60
                            worker.stats["last_error"] += f" · Chờ 60s trước khi nhận đơn {action} khác."
                        elif res["outcome"] in {"network_error", "missing_like_data", "missing_target_id"}:
                            account_cooldowns[account] = time.time() + 60
                            worker.stats["last_error"] += " · Chờ 60s trước khi thử lại tài khoản này."
                        elif res["outcome"] == "auth_expired":
                            warning = f"⚠️ {worker.stats['last_error']} → Tạm dừng tài khoản này."
                        elif res["outcome"] == "rate_limited":
                            account_cooldowns[account] = time.time() + 900
                        else:
                            consec_fails[account] = consec_fails.get(account, 0) + 1
                            if consec_fails[account] >= max_consec_fail:
                                until = time.time() + 900
                                account_cooldowns[account] = until
                                worker.stats["retry_at"][account] = until
                                warning = (f"⚠️ {worker.stats['last_error']} · @{account} nghỉ 15 phút sau "
                                           f"{consec_fails[account]} lỗi. Phiên vẫn chạy và sẽ tự thử đơn mới.")

                    completed_now = worker.stats["completed"]

                if warning:
                    notify(warning)
                counted = res.get("ok") or res["outcome"] == "report_pending"
                with inbox.condition:
                    cur_state = inbox.instagram_queue(worker.user_id)
                    cur_accs = cur_state["accounts"]
                    if account in cur_accs:
                        if cur_accs[0] != account:
                            # The previous head is unavailable. Give its replacement a full turn.
                            index = cur_accs.index(account)
                            cur_accs[:] = cur_accs[index:] + cur_accs[:index]
                            cur_state["issued"] = 0
                        if counted:
                            cur_state["issued"] += 1
                            if cur_state["issued"] >= cur_state["quota"]:
                                cur_accs.append(cur_accs.pop(0))
                                cur_state["issued"] = 0
                            cur_state["next_action"] = "follow" if action == "like" else "like"
                        inbox.save_instagram_queue(worker.user_id, cur_state)

                if res.get("ok") and completed_now > 0 and completed_now % 10 == 0:
                    notify(self.status_text(worker.user_id))

                if worker.max_orders == 0 or completed_now + worker.stats["deferred"] < worker.max_orders:
                    delay = max(int(cur_state["delay"]), int(order.get("retry_after") or services_delay[action]))
                    worker.wait_between_orders(delay)
        except Exception as exc:
            stop_reason = f"Lỗi hệ thống worker ({type(exc).__name__})."
        finally:
            if owns_pr_client and hasattr(worker_client, "session"):
                worker_client.session.close()
            with worker.lock:
                worker.stats["paused"] = dict(paused_accounts)
                st = dict(worker.stats)
                elapsed = format_duration(time.time() - worker.started_at)
            with self._lock:
                if self._workers.get(worker.user_id) is worker:
                    self._workers.pop(worker.user_id, None)
            paused_lines = ""
            if st["paused"]:
                paused_lines = "\n• Tạm dừng: " + ", ".join(f"@{u} ({r})" for u, r in list(st["paused"].items())[:5])
            notify(
                f"📊 Kết thúc Auto IG ({elapsed})\n"
                f"• Lý do: {stop_reason}\n"
                f"• Đã xử lý: {st['completed']} đơn (duyệt/chờ check: {st['on_check'] + st['approved']} · hỏng: {st['broken']} · bỏ qua: {st['failed']})\n"
                f"• Đã chuyển sang gửi lại kết quả: {st['deferred']} đơn\n"
                f"• Thưởng dự kiến: ${st['reward']:.4f}"
                f"{paused_lines}"
            )
