"""
PR.SOCIAL Public API v1 Python Client + Interactive CLI Menu
Docs: https://api.pr.social/docs/worker
"""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from threading import Lock
from typing import Any, Iterable, List, Optional, Sequence, Union

import requests

CONFIG_FILE = Path(__file__).resolve().parent / "config.json"


class PRSocialAPIError(Exception):
    """Lỗi từ PR.SOCIAL API (cả lỗi nghiệp vụ HTTP 200 lẫn lỗi transport)."""

    def __init__(
        self,
        code: str,
        *,
        status_code: int = 200,
        retry_after: Optional[int] = None,
        data: Optional[dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.retry_after = retry_after
        self.data = data or {}
        msg = f"Lỗi API [{code}] (HTTP {status_code})"
        if retry_after is not None:
            msg += f" | retry_after={retry_after}s"
        super().__init__(msg)


def _chunked(items: Sequence[Any], size: int) -> Iterable[List[Any]]:
    for i in range(0, len(items), size):
        yield list(items[i : i + size])


class PRSocialClient:
    """Client đầy đủ cho PR.SOCIAL Public API v1."""

    BASE_URL = "https://api.pr.social/api/v1"
    _rate_lock = Lock()
    _ip_backoff: dict[tuple[str, bool], float] = {}

    def __init__(
        self,
        api_token: str = "",
        *,
        base_url: str = BASE_URL,
        timeout: int = 30,
        program_header: Optional[str] = None,
    ) -> None:
        self.api_token = api_token.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})
        if program_header:
            self.session.headers.update({"X-PR-Program": program_header})

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        auth: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/{path.lstrip('/')}"
        query = {k: v for k, v in (params or {}).items() if v is not None}
        if auth:
            if not self.api_token:
                raise PRSocialAPIError("api_token_missing")
            query["api_token"] = self.api_token
        # PR.SOCIAL áp dụng HTTP 429 theo IP. Giữ báo kết quả tách khỏi nhóm lấy đơn.
        rate_scope = (self.base_url, path in {"/check", "/report", "/ignore", "/cancel"})
        with self._rate_lock:
            remaining = math.ceil(self._ip_backoff.get(rate_scope, 0) - time.monotonic())
        if remaining > 0:
            raise PRSocialAPIError("flood", status_code=429, retry_after=remaining)

        try:
            resp = self.session.request(
                method=method.upper(),
                url=url,
                params=query,
                json=json_body,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise PRSocialAPIError("network_error", status_code=0, data={"detail": str(exc)}) from exc

        if resp.status_code == 429:
            try:
                data = resp.json()
            except ValueError:
                data = {}
            data = data if isinstance(data, dict) else {}
            try:
                retry = max(1, int(data.get("retry_after") or resp.headers.get("Retry-After") or 60))
            except (TypeError, ValueError):
                retry = 60
            with self._rate_lock:
                self._ip_backoff[rate_scope] = max(self._ip_backoff.get(rate_scope, 0), time.monotonic() + retry)
            raise PRSocialAPIError("flood", status_code=429, retry_after=retry, data=data)

        try:
            data = resp.json()
        except ValueError as exc:
            raise PRSocialAPIError(
                "invalid_response",
                status_code=resp.status_code,
                data={"raw": resp.text[:500]},
            ) from exc

        if not isinstance(data, dict):
            raise PRSocialAPIError(
                "unexpected_payload",
                status_code=resp.status_code,
                data={"payload": data},
            )

        retry_after = data.get("retry_after")
        if retry_after is None and "Retry-After" in resp.headers:
            try:
                retry_after = int(resp.headers["Retry-After"])
            except ValueError:
                retry_after = None

        if resp.status_code != 200:
            raise PRSocialAPIError(
                str(data.get("error") or f"http_{resp.status_code}"),
                status_code=resp.status_code,
                retry_after=retry_after,
                data=data,
            )

        if "error" in data:
            raise PRSocialAPIError(
                str(data["error"]),
                status_code=resp.status_code,
                retry_after=retry_after,
                data=data,
            )

        return data

    # --- Hệ thống ---
    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health", auth=False)

    def get_services(self) -> dict[str, Any]:
        return self._request("GET", "/services")

    # --- Tài khoản ---
    def add_accounts(
        self,
        platform: str,
        usernames: Sequence[Union[str, dict[str, str]]],
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/accounts/add",
            json_body={"platform": platform, "usernames": list(usernames)},
        )

    def add_accounts_chunked(
        self,
        platform: str,
        usernames: Sequence[Union[str, dict[str, str]]],
        chunk_size: int = 1000,
    ) -> List[dict[str, Any]]:
        chunk_size = max(1, min(chunk_size, 1000))
        return [self.add_accounts(platform, c) for c in _chunked(usernames, chunk_size)]

    def list_accounts(
        self,
        *,
        platform: Optional[str] = None,
        status: Optional[str] = None,
        page: int = 1,
        limit: int = 100,
    ) -> dict[str, Any]:
        return self._request(
            "GET",
            "/accounts",
            params={
                "platform": platform or None,
                "status": status or None,
                "page": page,
                "limit": max(1, min(limit, 500)),
            },
        )

    def unlink_accounts(self, platform: str, usernames: Sequence[str]) -> dict[str, Any]:
        return self._request(
            "POST",
            "/accounts/unlink",
            json_body={"platform": platform, "usernames": list(usernames)},
        )

    def unlink_accounts_chunked(
        self,
        platform: str,
        usernames: Sequence[str],
        chunk_size: int = 1000,
    ) -> List[dict[str, Any]]:
        chunk_size = max(1, min(chunk_size, 1000))
        return [self.unlink_accounts(platform, c) for c in _chunked(usernames, chunk_size)]

    def confirm_instagram_accounts(
        self,
        *,
        usernames: Optional[Sequence[str]] = None,
        post: bool = False,
        fresh: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if usernames:
            params["usernames"] = ",".join(usernames)
        if post:
            params["post"] = "1"
            if fresh:
                params["fresh"] = "1"
        return self._request("GET", "/accounts/confirm", params=params)

    def get_instagram_limits(
        self,
        *,
        usernames: Optional[Sequence[str]] = None,
        page: Optional[int] = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if usernames:
            params["usernames"] = ",".join(usernames)
        elif page is not None:
            params["page"] = page
        return self._request("GET", "/accounts/limits", params=params)

    # --- Batch mode ---
    def get_orders(self, service_id: int, count: int = 1) -> dict[str, Any]:
        return self._request(
            "POST",
            "/getOrders",
            json_body={"service_id": service_id, "count": max(1, min(count, 200))},
        )

    def report(self, reports: Sequence[dict[str, Any]]) -> dict[str, Any]:
        return self._request(
            "POST",
            "/report",
            json_body={"reports": list(reports)},
        )

    def report_chunked(
        self,
        reports: Sequence[dict[str, Any]],
        chunk_size: int = 500,
    ) -> List[dict[str, Any]]:
        chunk_size = max(1, min(chunk_size, 500))
        return [self.report(c) for c in _chunked(reports, chunk_size)]

    # --- Single mode ---
    def get_order(self, service_id: int, account_identity: str) -> dict[str, Any]:
        return self._request(
            "GET",
            "/getOrder",
            params={"service_id": service_id, "account_identity": account_identity},
        )

    def check_order(self, order_id: int, account_identity: str) -> dict[str, Any]:
        return self._request(
            "GET",
            "/check",
            params={"order_id": order_id, "account_identity": account_identity},
        )

    def ignore_order(self, order_id: int, account_identity: str) -> dict[str, Any]:
        return self._request(
            "GET",
            "/ignore",
            params={"order_id": order_id, "account_identity": account_identity},
        )

    def cancel_order(self, order_id: int, account_identity: str) -> dict[str, Any]:
        return self._request(
            "GET",
            "/cancel",
            params={"order_id": order_id, "account_identity": account_identity},
        )

    # --- Website Traffic ---
    def traffic_services(self) -> dict[str, Any]:
        return self._request("GET", "/traffic/services")

    def traffic_orders(
        self,
        *,
        service_ids: Optional[Sequence[int]] = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": max(1, min(limit, 500))}
        if service_ids:
            params["service_ids"] = ",".join(str(s) for s in service_ids)
        return self._request("GET", "/traffic/orders", params=params)

    def traffic_take(self, order_ids: Sequence[int]) -> dict[str, Any]:
        return self._request("POST", "/traffic/take", json_body={"order_ids": list(order_ids)})

    def traffic_report(self, reports: Sequence[dict[str, Any]]) -> dict[str, Any]:
        return self._request("POST", "/traffic/report", json_body={"reports": list(reports)})

    def traffic_taken(self) -> dict[str, Any]:
        return self._request("GET", "/traffic/taken")

    def traffic_release(self, order_ids: Sequence[int]) -> dict[str, Any]:
        return self._request("POST", "/traffic/release", json_body={"order_ids": list(order_ids)})


# ======================================================================
# Quản lý config & hàm hỗ trợ nhập liệu
# ======================================================================

def load_config() -> dict[str, Any]:
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {}


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def mask_token(token: str) -> str:
    if not token:
        return "(chưa cài đặt)"
    if len(token) <= 12:
        return token[:4] + "***"
    return f"{token[:9]}...{token[-4:]}"


def print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def ask_int(prompt: str, default: Optional[int] = None) -> int:
    while True:
        raw = input(prompt).strip()
        if not raw and default is not None:
            return default
        try:
            return int(raw)
        except ValueError:
            print("  -> Vui lòng nhập một số nguyên hợp lệ.")


def ask_int_list(prompt: str) -> List[int]:
    while True:
        raw = input(prompt).strip()
        if not raw:
            return []
        try:
            return [int(x.strip()) for x in raw.split(",") if x.strip()]
        except ValueError:
            print("  -> Vui lòng nhập các số cách nhau bởi dấu phẩy (vd: 630,4920).")


def read_usernames_input(*, allow_country: bool = False) -> List[Any]:
    print("  Chọn cách nhập danh sách tài khoản:")
    print("    [1] Nhập tay (cách nhau bằng dấu phẩy)")
    print("    [2] Đọc từ file .txt (mỗi dòng 1 username)")
    mode = input("  Chọn (1/2): ").strip()

    raw_items: List[str] = []
    if mode == "2":
        path_str = input("  Đường dẫn file .txt (có thể kéo thả vào CMD): ").strip().strip('"').strip("'")
        p = Path(path_str)
        if not p.is_file():
            print(f"  -> Không tìm thấy file: {p}")
            return []
        lines = p.read_text(encoding="utf-8-sig").splitlines()
        raw_items = [ln.strip() for ln in lines if ln.strip() and not ln.strip().startswith("#")]
        print(f"  -> Đã đọc {len(raw_items)} dòng từ {p.name}")
    else:
        hint = " (hỗ trợ user|VN nếu kèm quốc gia)" if allow_country else ""
        text = input(f"  Nhập usernames cách nhau bởi dấu phẩy{hint}: ").strip()
        raw_items = [x.strip() for x in text.split(",") if x.strip()]

    if not allow_country:
        return [x.split("|", 1)[0].strip() for x in raw_items]

    result: List[Any] = []
    for item in raw_items:
        if "|" in item:
            name, country = item.split("|", 1)
            result.append({"username": name.strip(), "country": country.strip().upper()})
        else:
            result.append(item)
    return result


def ensure_token(client: PRSocialClient, cfg: dict[str, Any]) -> bool:
    if client.api_token:
        return True
    print("\n  [!] Chưa có API Token. Hãy vào mục [11] để nhập token (bắt đầu bằng prsa_).")
    return False


def pause() -> None:
    input("\nNhấn Enter để quay lại menu...")


# ======================================================================
# Các chức năng trong menu
# ======================================================================

def action_set_token(client: PRSocialClient, cfg: dict[str, Any]) -> None:
    print("\n--- CÀI ĐẶT API TOKEN ---")
    print(f"Token hiện tại: {mask_token(client.api_token)}")
    token = input("Nhập API Token mới (Enter để giữ nguyên): ").strip()
    if token:
        if not token.startswith("prsa_"):
            print("  [Lưu ý] Theo tài liệu API, token thường bắt đầu bằng 'prsa_'.")
        client.api_token = token
        cfg["api_token"] = token
        save_config(cfg)
        print(f"  -> Đã lưu token vào {CONFIG_FILE.name}")

    header = input("X-PR-Program header (Enter để bỏ qua/giữ nguyên, '-' để xóa): ").strip()
    if header == "-":
        cfg.pop("program_header", None)
        client.session.headers.pop("X-PR-Program", None)
        save_config(cfg)
        print("  -> Đã xóa X-PR-Program header.")
    elif header:
        cfg["program_header"] = header
        client.session.headers["X-PR-Program"] = header
        save_config(cfg)
        print(f"  -> Đã lưu X-PR-Program: {header}")


def action_health(client: PRSocialClient) -> None:
    print("\n--- KIỂM TRA HEALTH ---")
    res = client.health()
    print_json(res)


def action_services(client: PRSocialClient) -> None:
    print("\n--- DANH SÁCH DỊCH VỤ ---")
    res = client.get_services()
    services = res.get("services", [])
    flt = input("Lọc theo platform (Enter để xem tất cả): ").strip().lower()
    only_avail = input("Chỉ hiện dịch vụ có available > 0? (y/N): ").strip().lower() == "y"

    shown = []
    for s in services:
        if flt and s.get("platform", "").lower() != flt:
            continue
        if only_avail and int(s.get("available", 0)) <= 0:
            continue
        shown.append(s)

    print(f"\nTìm thấy {len(shown)}/{len(services)} dịch vụ:")
    print(f"{'ID':>5} | {'Platform':<10} | {'Action':<10} | {'Avail':>6} | {'Reward':>10} | {'Delay':>5} | Name")
    print("-" * 95)
    for s in shown:
        print(
            f"{s['service_id']:>5} | {s['platform']:<10} | {s['action']:<10} "
            f"| {s['available']:>6} | ${s['reward']:<9} | {s['delay']:>4}s | {s['name']}"
        )


def action_add_accounts(client: PRSocialClient) -> None:
    print("\n--- LIÊN KẾT TÀI KHOẢN (/accounts/add) ---")
    platform = input("Nhập platform (vd: tiktok, instagram, twitter, youtube, telegram): ").strip().lower()
    if not platform:
        print("  -> Đã hủy.")
        return
    usernames = read_usernames_input(allow_country=True)
    if not usernames:
        print("  -> Không có tài khoản nào để thêm.")
        return

    results = client.add_accounts_chunked(platform, usernames)
    for idx, res in enumerate(results, 1):
        print(f"\n[Batch {idx}/{len(results)}]")
        print(
            f"  added={res.get('added', 0)} | reactivated={res.get('reactivated', 0)} "
            f"| already_yours={res.get('already_yours', 0)} | check_queued={res.get('check_queued', 0)} "
            f"| total_active={res.get('total_active')}/{res.get('max_accounts')}"
        )
        for key in ("taken", "invalid", "limit_reached", "on_site"):
            if res.get(key):
                print(f"  {key}: {res[key]}")
        if res.get("confirm"):
            print(f"  confirm (IG): {res['confirm']}")


def action_list_accounts(client: PRSocialClient) -> None:
    print("\n--- DANH SÁCH TÀI KHOẢN (/accounts) ---")
    platform = input("Lọc platform (Enter = tất cả): ").strip().lower() or None
    status = input("Lọc status active/unlinked/banned (Enter = active): ").strip().lower() or None
    page = ask_int("Trang (mặc định 1): ", default=1)
    limit = ask_int("Số lượng/trang (1-500, mặc định 50): ", default=50)

    res = client.list_accounts(platform=platform, status=status, page=page, limit=limit)
    accounts = res.get("accounts", [])
    print(f"\nTổng: {res.get('total', len(accounts))} | Trang {res.get('page', page)} | Hiển thị {len(accounts)}:")
    print(f"{'ID':>6} | {'Platform':<10} | {'Username':<24} | {'Status':<8} | {'Check':<8} | {'Done':>5} | Reason")
    print("-" * 95)
    for a in accounts:
        print(
            f"{a.get('id', ''):>6} | {a.get('platform', ''):<10} | {a.get('username', ''):<24} "
            f"| {a.get('status', ''):<8} | {a.get('check_status', ''):<8} "
            f"| {a.get('tasks_completed', 0):>5} | {a.get('check_reason') or ''}"
        )


def action_unlink_accounts(client: PRSocialClient) -> None:
    print("\n--- GỠ LIÊN KẾT TÀI KHOẢN (/accounts/unlink) ---")
    platform = input("Nhập platform: ").strip().lower()
    if not platform:
        print("  -> Đã hủy.")
        return
    usernames = read_usernames_input(allow_country=False)
    if not usernames:
        print("  -> Không có tài khoản nào.")
        return
    confirm = input(f"Xác nhận gỡ {len(usernames)} tài khoản trên '{platform}'? (y/N): ").strip().lower()
    if confirm != "y":
        print("  -> Đã hủy.")
        return
    for idx, res in enumerate(client.unlink_accounts_chunked(platform, usernames), 1):
        print(f"\n[Batch {idx}]")
        print_json(res)


def action_ig_confirm(client: PRSocialClient) -> None:
    print("\n--- INSTAGRAM: XÁC MINH TÀI KHOẢN (/accounts/confirm) ---")
    raw = input("Nhập usernames cách nhau dấu phẩy (Enter = tất cả chưa confirm): ").strip()
    usernames = [x.strip() for x in raw.split(",") if x.strip()] or None
    post = input("Yêu cầu post xác minh? post=1 (y/N): ").strip().lower() == "y"
    fresh = False
    if post:
        fresh = input("Cấp thời gian mới cho acc đang waiting? fresh=1 (y/N): ").strip().lower() == "y"
    res = client.confirm_instagram_accounts(usernames=usernames, post=post, fresh=fresh)
    print_json(res)


def action_ig_limits(client: PRSocialClient) -> None:
    print("\n--- INSTAGRAM: HẠN MỨC PACE/GIỜ/NGÀY (/accounts/limits) ---")
    raw = input("Nhập usernames cách nhau dấu phẩy (Enter = theo trang): ").strip()
    if raw:
        usernames = [x.strip() for x in raw.split(",") if x.strip()]
        res = client.get_instagram_limits(usernames=usernames)
    else:
        page = ask_int("Trang (mặc định 1): ", default=1)
        res = client.get_instagram_limits(page=page)
    print_json(res)


def action_batch_test(client: PRSocialClient) -> None:
    print("\n--- BATCH MODE: LẤY ĐƠN (/getOrders) ---")
    service_id = ask_int("Nhập service_id: ")
    count = ask_int("Số đơn muốn lấy (1-200, mặc định 5): ", default=5)
    res = client.get_orders(service_id=service_id, count=count)
    orders = res.get("orders", [])
    print(f"\nĐã nhận: {res.get('issued', len(orders))} đơn | TTL={res.get('ttl')}s")
    if res.get("skipped"):
        print("Skipped (IG pace):", res["skipped"])
    if not orders:
        return

    for i, o in enumerate(orders, 1):
        print(
            f"  [{i}] order_id={o['order_id']} | account={o['account']} "
            f"| reward=${o.get('reward')} | url={o['url']}"
        )

    print("\nBạn muốn xử lý các đơn này thế nào?")
    print("  [1] Báo hoàn thành TẤT CẢ (/report)")
    print("  [2] Bỏ qua TẤT CẢ (/ignore)")
    print("  [3] Hủy TẤT CẢ vì link hỏng (/cancel)")
    print("  [0] Giữ nguyên (nhớ xử lý trong vòng 600s)")
    choice = input("Chọn: ").strip()

    if choice == "1":
        payload = [{"order_id": o["order_id"], "account": o["account"]} for o in orders]
        print_json(client.report_chunked(payload))
    elif choice == "2":
        for o in orders:
            print(o["order_id"], o["account"], "->", client.ignore_order(o["order_id"], o["account"]))
    elif choice == "3":
        for o in orders:
            print(o["order_id"], o["account"], "->", client.cancel_order(o["order_id"], o["account"]))


def action_single_test(client: PRSocialClient) -> None:
    print("\n--- SINGLE MODE: LẤY 1 ĐƠN (/getOrder) ---")
    service_id = ask_int("Nhập service_id: ")
    acc = input("Nhập account_identity: ").strip()
    if not acc:
        print("  -> Đã hủy.")
        return

    res = client.get_order(service_id=service_id, account_identity=acc)
    order = res.get("response", {})
    print_json(res)
    order_id = order.get("id")
    if not order_id:
        return

    print("\nHành động tiếp theo:")
    print("  [1] Xác nhận hoàn thành (/check)")
    print("  [2] Bỏ qua đơn (/ignore)")
    print("  [3] Hủy đơn link hỏng (/cancel)")
    print("  [0] Chưa làm gì")
    choice = input("Chọn: ").strip()
    if choice == "1":
        print_json(client.check_order(order_id, acc))
    elif choice == "2":
        print_json(client.ignore_order(order_id, acc))
    elif choice == "3":
        print_json(client.cancel_order(order_id, acc))


def action_traffic_menu(client: PRSocialClient) -> None:
    while True:
        print("\n--- WEBSITE TRAFFIC ---")
        print("  [1] Danh sách dịch vụ traffic (/traffic/services)")
        print("  [2] Xem đơn traffic đang mở (/traffic/orders)")
        print("  [3] Nhận đơn traffic (/traffic/take)")
        print("  [4] Báo cáo tiến độ traffic (/traffic/report)")
        print("  [5] Xem đơn traffic đang giữ (/traffic/taken)")
        print("  [6] Trả đơn traffic về pool (/traffic/release)")
        print("  [0] Quay lại menu chính")
        ch = input("Chọn: ").strip()
        try:
            if ch == "0":
                return
            elif ch == "1":
                print_json(client.traffic_services())
            elif ch == "2":
                sids = ask_int_list("Lọc service_ids (cách nhau dấu phẩy, Enter = tất cả): ")
                limit = ask_int("Limit (1-500, mặc định 20): ", default=20)
                print_json(client.traffic_orders(service_ids=sids or None, limit=limit))
            elif ch == "3":
                oids = ask_int_list("Nhập order_ids cần nhận (cách nhau dấu phẩy): ")
                if oids:
                    print_json(client.traffic_take(oids))
            elif ch == "4":
                oid = ask_int("order_id: ")
                delivered = ask_int("delivered (tổng lượt đã giao cộng dồn): ")
                done = input("Đánh dấu hoàn tất/kết thúc đơn? done=true (y/N): ").strip().lower() == "y"
                item: dict[str, Any] = {"order_id": oid, "delivered": delivered}
                if done:
                    item["done"] = True
                print_json(client.traffic_report([item]))
            elif ch == "5":
                print_json(client.traffic_taken())
            elif ch == "6":
                oids = ask_int_list("Nhập order_ids cần trả (cách nhau dấu phẩy): ")
                if oids:
                    print_json(client.traffic_release(oids))
            else:
                print("  -> Lựa chọn không hợp lệ.")
        except PRSocialAPIError as err:
            print(f"\n[!] {err}")
            if err.data:
                print_json(err.data)
        pause()


# ======================================================================
# Main Loop
# ======================================================================

def main() -> None:
    cfg = load_config()
    api_token = os.getenv("PR_SOCIAL_API_TOKEN") or cfg.get("api_token", "")
    program_header = cfg.get("program_header")

    client = PRSocialClient(api_token=api_token, program_header=program_header)

    if not client.api_token:
        print("=" * 56)
        print("  CHÀO MỪNG ĐẾN VỚI PR.SOCIAL API TOOL")
        print("=" * 56)
        entered = input("Nhập API Token (prsa_...) hoặc Enter để vào menu trước: ").strip()
        if entered:
            client.api_token = entered
            cfg["api_token"] = entered
            save_config(cfg)
            print(f"-> Đã lưu API Token vào {CONFIG_FILE.name}")

    while True:
        print("\n" + "=" * 56)
        print("  PR.SOCIAL PUBLIC API v1 - MENU ĐIỀU KHIỂN")
        print(f"  Token: {mask_token(client.api_token)}")
        print("=" * 56)
        print("  [1] Kiểm tra trạng thái API (/health)")
        print("  [2] Xem danh sách dịch vụ (/services)")
        print("  [3] Liên kết tài khoản (/accounts/add)")
        print("  [4] Xem tài khoản đã liên kết (/accounts)")
        print("  [5] Gỡ liên kết tài khoản (/accounts/unlink)")
        print("  [6] Instagram: Xác minh tài khoản (/accounts/confirm)")
        print("  [7] Instagram: Xem hạn mức (/accounts/limits)")
        print("  [8] Batch mode: Lấy & xử lý đơn (/getOrders, /report)")
        print("  [9] Single mode: Lấy & xử lý 1 đơn (/getOrder, /check)")
        print(" [10] Website Traffic (/traffic/*)")
        print(" [11] Cài đặt / Đổi API Token (lưu config.json)")
        print("  [0] Thoát")
        print("-" * 56)

        choice = input("Chọn chức năng: ").strip()
        if choice == "0":
            print("Đã thoát.")
            break

        try:
            if choice == "1":
                action_health(client)
            elif choice == "11":
                action_set_token(client, cfg)
            elif choice in {"2", "3", "4", "5", "6", "7", "8", "9", "10"}:
                if not ensure_token(client, cfg):
                    pause()
                    continue
                if choice == "2":
                    action_services(client)
                elif choice == "3":
                    action_add_accounts(client)
                elif choice == "4":
                    action_list_accounts(client)
                elif choice == "5":
                    action_unlink_accounts(client)
                elif choice == "6":
                    action_ig_confirm(client)
                elif choice == "7":
                    action_ig_limits(client)
                elif choice == "8":
                    action_batch_test(client)
                elif choice == "9":
                    action_single_test(client)
                elif choice == "10":
                    action_traffic_menu(client)
                    continue
            else:
                print("  -> Lựa chọn không hợp lệ, vui lòng nhập 0-11.")
                continue
        except PRSocialAPIError as err:
            print(f"\n[!] {err}")
            if err.data:
                print_json(err.data)
        except ValueError as err:
            print(f"\n[!] Dữ liệu không hợp lệ: {err}")

        pause()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nĐã dừng chương trình (Ctrl+C).")
