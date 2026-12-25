#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Engine Instagram (Follow + Like/Tym) & chuẩn hóa Proxy đa định dạng (nâng cấp từ backup_v16.py)."""

import json
import re
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

try:
    from curl_cffi import requests as http_lib
    USING_CURL_CFFI = True
except ImportError:
    import requests as http_lib
    USING_CURL_CFFI = False

IG_BASE = "https://www.instagram.com"
IG_APP_ID = "936619743392459"
IG_ASBD_ID = "359341"
IG_FOLLOW_DOC_ID = "26508036048874888"
IG_LIKE_DOC_ID = "29239450962377927"
IG_LIKE_MUTATION = "usePolarisLikeMediaXIGLikeMutation"
IG_SHORTCODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def parse_cookie_header(cookie_str: str) -> Dict[str, str]:
    cookies: Dict[str, str] = {}
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            ck, cv = k.strip(), v.strip()
            if ck and cv:
                cookies[ck] = cv
    return cookies


def merge_cookie_headers(base_cookie: str, new_pairs: Dict[str, str]) -> str:
    merged = parse_cookie_header(base_cookie)
    for k, v in new_pairs.items():
        if k and v is not None and str(v).strip() and str(v).strip().lower() != "deleted":
            merged[k.strip()] = str(v).strip()
    return "; ".join(f"{k}={v}" for k, v in merged.items())


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return "(Trống)"
    if len(s) <= 14:
        return s[:3] + "***"
    return f"{s[:6]}...{s[-4:]}"


def _valid_port(raw: str) -> Optional[int]:
    if not raw or not raw.isdigit():
        return None
    p = int(raw)
    return p if 1 <= p <= 65535 else None


def normalize_proxy_url(raw_proxy: str) -> str:
    """
    Chuẩn hóa TẤT CẢ các dạng proxy về URL chuẩn (`scheme://[user:pass@]host:port`):
      - none / clear / off / server / direct / - -> "" (IP server gốc)
      - ip:port
      - ip:port:user:pass
      - user:pass:ip:port
      - user:pass@ip:port
      - http(s)://... | socks4://... | socks5://... | socks5h://...
      - http://ip:port:user:pass | socks5:ip:port:user:pass | socks5|ip:port:user:pass
      - [ipv6]:port | [ipv6]:port:user:pass
    """
    s = (raw_proxy or "").strip()
    if not s or s.lower() in {"none", "clear", "off", "server", "direct", "null", "-", "goc", "gốc"}:
        return ""

    # Trường hợp viết scheme:ip:port... hoặc scheme|ip:port...
    m_pref = re.match(r"^(https?|socks4a?|socks5h?)\s*[:|]\s*(?!//)(.+)$", s, re.IGNORECASE)
    if m_pref:
        scheme = m_pref.group(1).lower()
        rest = m_pref.group(2).strip()
    elif "://" in s:
        scheme, rest = s.split("://", 1)
        scheme = scheme.lower().strip()
        rest = rest.strip().rstrip("/")
    else:
        scheme = "http"
        rest = s.rstrip("/")

    if scheme not in {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}:
        raise ValueError(f"Giao thức proxy không hỗ trợ: {scheme}")

    # Nếu đã là dạng [user:pass@]host:port chuẩn (tránh nhận nhầm '@' nằm trong password của ip:port:user:pass)
    if "@" in rest:
        auth_part, host_port = rest.rsplit("@", 1)
        if ":" in auth_part and re.fullmatch(r"(?:\[[^\]]+\]|[^:@/]+):\d{1,5}", host_port):
            user, passwd = auth_part.split(":", 1)
            host, port_str = host_port.rsplit(":", 1)
            port = _valid_port(port_str)
            if not host or port is None:
                raise ValueError(f"Host/Port proxy không hợp lệ: {raw_proxy}")
            u_q = urllib.parse.quote(urllib.parse.unquote(user), safe="")
            p_q = urllib.parse.quote(urllib.parse.unquote(passwd), safe="")
            return f"{scheme}://{u_q}:{p_q}@{host}:{port}"

    # Xử lý IPv6 dạng [addr]:port[:user:pass]
    if rest.startswith("["):
        m6 = re.match(r"^(\[[^\]]+\]):(\d{1,5})(?::([^:]+):(.+))?$", rest)
        if not m6:
            raise ValueError(f"Proxy IPv6 không hợp lệ: {raw_proxy}")
        host, port_str, user, passwd = m6.groups()
        port = _valid_port(port_str)
        if port is None:
            raise ValueError(f"Cổng proxy không hợp lệ: {raw_proxy}")
        if user is not None:
            u_q = urllib.parse.quote(urllib.parse.unquote(user), safe="")
            p_q = urllib.parse.quote(urllib.parse.unquote(passwd or ""), safe="")
            return f"{scheme}://{u_q}:{p_q}@{host}:{port}"
        return f"{scheme}://{host}:{port}"

    parts = rest.split(":")
    if len(parts) == 2:
        host, port_str = parts[0].strip(), parts[1].strip()
        port = _valid_port(port_str)
        if not host or port is None:
            raise ValueError(f"Proxy ip:port không hợp lệ: {raw_proxy}")
        return f"{scheme}://{host}:{port}"

    if len(parts) == 4:
        # Ưu tiên ip:port:user:pass; nếu part[1] không phải port thì thử user:pass:ip:port
        p1 = _valid_port(parts[1].strip())
        p3 = _valid_port(parts[3].strip())
        if p1 is not None and parts[0].strip():
            host, port, user, passwd = parts[0].strip(), p1, parts[2].strip(), parts[3].strip()
        elif p3 is not None and parts[2].strip():
            user, passwd, host, port = parts[0].strip(), parts[1].strip(), parts[2].strip(), p3
        else:
            raise ValueError(f"Proxy 4 phần không hợp lệ: {raw_proxy}")
        u_q = urllib.parse.quote(urllib.parse.unquote(user), safe="")
        p_q = urllib.parse.quote(urllib.parse.unquote(passwd), safe="")
        return f"{scheme}://{u_q}:{p_q}@{host}:{port}"

    # Hỗ trợ trường hợp password có dấu ':' ở cuối dạng ip:port:user:pa:ss
    if len(parts) > 4 and _valid_port(parts[1].strip()) is not None and parts[0].strip():
        host = parts[0].strip()
        port = int(parts[1].strip())
        user = parts[2].strip()
        passwd = ":".join(parts[3:]).strip()
        u_q = urllib.parse.quote(urllib.parse.unquote(user), safe="")
        p_q = urllib.parse.quote(urllib.parse.unquote(passwd), safe="")
        return f"{scheme}://{u_q}:{p_q}@{host}:{port}"

    raise ValueError(f"Không nhận diện được định dạng proxy: {raw_proxy}")


def mask_proxy_url(proxy_url: str) -> str:
    p = (proxy_url or "").strip()
    if not p:
        return "IP server gốc"
    try:
        parsed = urllib.parse.urlparse(p)
        port = f":{parsed.port}" if parsed.port else ""
        if parsed.username:
            return f"{parsed.scheme}://***@{parsed.hostname}{port}"
        return f"{parsed.scheme}://{parsed.hostname}{port}"
    except Exception:
        return mask_secret(p)


def parse_ig_account_lines(text: str, max_items: int = 500) -> List[Dict[str, str]]:
    """
    Parse danh sách tài khoản IG chuẩn: `username|cookie|proxy` (mỗi acc 1 dòng; proxy có thể bỏ trống).
    """
    items: Dict[str, Dict[str, str]] = {}
    for idx, raw_line in enumerate((text or "").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" not in line:
            raise ValueError(
                f"Dòng {idx} sai định dạng! Bắt buộc dùng: username|cookie|proxy (proxy có thể có hoặc không)."
            )
        parts = line.split("|", 2)
        raw_user = parts[0].strip().removeprefix("@").lower()
        if not re.fullmatch(r"[a-z0-9._]{1,30}", raw_user):
            raise ValueError(f"Dòng {idx}: username Instagram không hợp lệ.")

        raw_cookie = parts[1].strip()
        # Identity-bearing cookie fields must be unambiguous. Do not let a
        # second field silently replace the first, or echo secrets on error.
        seen_identity = set()
        for part in raw_cookie.split(";"):
            key, sep, _ = part.partition("=")
            key = key.strip().lower()
            if sep and key in {"ds_user_id", "sessionid", "csrftoken"}:
                if key in seen_identity:
                    raise ValueError(f"Dòng {idx} (@{raw_user}): trường cookie bị trùng ({key}); cần xác minh lại phiên.")
                seen_identity.add(key)
        c_map = parse_cookie_header(raw_cookie)
        if not raw_cookie or "=" not in raw_cookie or not c_map:
            raise ValueError(f"Dòng {idx} (@{raw_user}): thiếu hoặc sai định dạng Cookie Instagram.")
        if not (c_map.get("sessionid") or c_map.get("csrftoken")):
            raise ValueError(f"Dòng {idx} (@{raw_user}): Cookie cần có sessionid hoặc csrftoken.")

        raw_proxy = parts[2].strip() if len(parts) >= 3 else ""
        try:
            norm_proxy = normalize_proxy_url(raw_proxy) if raw_proxy else ""
        except ValueError:
            raise ValueError(f"Dòng {idx} (@{raw_user}): proxy không hợp lệ.") from None

        item = {"username": raw_user, "cookie": raw_cookie, "proxy": norm_proxy}
        if raw_user in items and items[raw_user] != item:
            raise ValueError(f"Dòng {idx} (@{raw_user}): có hai bản ghi phiên khác nhau cho cùng username.")
        items[raw_user] = item
        if len(items) > max_items:
            raise ValueError(f"Hàng chờ hỗ trợ tối đa {max_items} tài khoản Instagram.")

    if not items:
        raise ValueError("Không có dòng dữ liệu username|cookie|proxy nào hợp lệ.")
    return list(items.values())


def parse_proxy_lines(text: str) -> Tuple[Dict[str, str], List[str]]:
    """
    Parse danh sách proxy từ file .txt hoặc tin nhắn:
      - `username|proxy` -> trả về dict {username: norm_proxy}
      - `proxy` -> trả về list [norm_proxy, ...]
    """
    targeted: Dict[str, str] = {}
    pool: List[str] = []
    for idx, raw_line in enumerate((text or "").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            u_raw, p_raw = line.split("|", 1)
            u_clean = u_raw.strip().removeprefix("@").lower()
            # Nếu là socks5|ip:port:user:pass thì không phải username|proxy
            if u_clean in {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}:
                pool.append(normalize_proxy_url(line))
            else:
                if not re.fullmatch(r"[a-z0-9._]{1,30}", u_clean):
                    raise ValueError(f"Dòng {idx}: username '{u_raw.strip()}' không hợp lệ.")
                targeted[u_clean] = normalize_proxy_url(p_raw)
        else:
            pool.append(normalize_proxy_url(line))
    if not targeted and not pool:
        raise ValueError("Danh sách proxy trống.")
    return targeted, pool


def looks_like_proxy_batch(text: str) -> bool:
    """Nhận diện nhanh text/file tải lên là danh sách proxy (không chứa cookie '=')"""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        return False
    if any("=" in ln for ln in lines[:5]):
        return False
    try:
        targeted, pool = parse_proxy_lines("\n".join(lines[:5]))
        return bool(targeted or pool)
    except ValueError:
        return False


def extract_instagram_username(target_url: str, fallback_target: str = "") -> str:
    reserved = {"p", "reel", "reels", "stories", "explore", "accounts", "direct", "tv", "share"}
    for raw in (target_url, fallback_target):
        s = (raw or "").strip()
        if not s:
            continue
        if s.startswith("@"):
            u = s.lstrip("@").split("/")[0].split("?")[0].strip()
            if u and u.lower() not in reserved:
                return u
        if "instagram.com" in s.lower():
            if "://" not in s:
                s = "https://" + s.lstrip("/")
            parsed = urllib.parse.urlparse(s)
            segs = [seg for seg in parsed.path.split("/") if seg]
            if segs:
                first = segs[0].lstrip("@")
                if first.lower() not in reserved:
                    return first
                if first.lower() == "_u" and len(segs) > 1:
                    return segs[1].lstrip("@")
        elif re.match(r"^[A-Za-z0-9._]{1,30}$", s) and s.lower() not in reserved:
            return s
    return ""


def extract_instagram_shortcode(post_url: str) -> str:
    s = (post_url or "").strip()
    if not s:
        return ""
    m = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{5,24}", s):
        return s
    return ""


def shortcode_to_media_id(shortcode: str) -> str:
    if not shortcode:
        return ""
    media_id = 0
    for ch in shortcode:
        if ch not in IG_SHORTCODE_ALPHABET:
            return ""
        media_id = (media_id * 64) + IG_SHORTCODE_ALPHABET.index(ch)
    return str(media_id) if media_id > 0 else ""


class InstagramWebClient:
    """Client tự động Follow & Like (Tym) Instagram Web, hỗ trợ Proxy riêng từng acc hoặc IP server gốc."""

    def __init__(self, cookie: str = "", proxy: str = "", timeout: int = 20):
        self.cookie = (cookie or "").strip()
        self.proxy = (proxy or "").strip()
        self.timeout = timeout
        self._req_counter = 1
        self._session_tokens: Dict[str, Any] = {}
        self._session_tokens_ts: float = 0.0
        self._uid_cache: Dict[str, str] = {}
        self._ig_www_claim: str = "0"
        self._identity_conflict = ""
        self.diagnostic: Dict[str, Any] = {
            "stage": "", "http_status": None, "error_code": "",
            "actor_id": self.get_logged_in_uid(), "identity": "unknown", "target": "",
        }
        self.session = self._create_session()

    def _diag(self, stage: str, *, status: Optional[int] = None, code: str = "", target: str = "") -> None:
        self.diagnostic["stage"] = stage
        if status is not None:
            self.diagnostic["http_status"] = status
        if code:
            self.diagnostic["error_code"] = code
        if target:
            self.diagnostic["target"] = target

    def _create_session(self) -> Any:
        sess = http_lib.Session(impersonate="chrome") if USING_CURL_CFFI else http_lib.Session()
        if self.proxy:
            try:
                sess.proxies = {"http": self.proxy, "https": self.proxy}
            except Exception:
                pass
        return sess

    def _reset_connection_state(self) -> None:
        self._session_tokens = {}
        self._session_tokens_ts = 0.0
        self._uid_cache.clear()
        self._ig_www_claim = "0"
        self._req_counter = 1
        self.diagnostic = {"stage": "", "http_status": None, "error_code": "",
                           "actor_id": self.get_logged_in_uid(), "identity": "unknown", "target": ""}
        self.close()
        self.session = self._create_session()

    def set_cookie(self, cookie: str) -> None:
        # A new credential must never inherit the previous connection's cookie jar.
        self.cookie = (cookie or "").strip()
        self._identity_conflict = ""
        self._reset_connection_state()

    def set_proxy(self, proxy: str) -> None:
        new_p = (proxy or "").strip()
        if new_p != self.proxy:
            self.proxy = new_p
            self._reset_connection_state()

    def _identity_failure(self, actor: str, *, observed: bool = False):
        """Refuse any state-changing action if the identity is ambiguous."""
        uid = self.get_logged_in_uid()
        actual = str(actor or "")
        if self._identity_conflict:
            code = self._identity_conflict
            label = "không khớp" if code == "actor_mismatch" else "chưa xác minh"
        elif uid and actual and actual != "0" and uid != actual:
            code, label = "actor_mismatch", "không khớp"
        elif not observed or not uid.isdecimal() or not actual.isdecimal() or actual == "0" or uid == "0":
            code, label = "actor_unverified", "chưa xác minh"
        else:
            self.diagnostic["actor_id"] = actual
            self.diagnostic["identity"] = "khớp"
            return None
        self._identity_conflict = code
        self._session_tokens = {}
        self._session_tokens_ts = 0.0
        self.diagnostic["identity"] = label
        self._diag("ig_context", code=code)
        message = ("ID trong phiên không khớp với ID đọc được từ Instagram."
                   if code == "actor_mismatch" else "Không đủ dữ liệu để xác minh danh tính Instagram.")
        return {"ok": False, "auth_expired": True, "identity_mismatch": code == "actor_mismatch",
                "error_code": code, "error": f"Dừng an toàn ({code}): {message} Kiểm tra lại phiên đăng nhập."}

    def close(self) -> None:
        if self.session is not None and hasattr(self.session, "close"):
            try:
                self.session.close()
            except Exception:
                pass

    @property
    def is_configured(self) -> bool:
        c = parse_cookie_header(self.cookie)
        return bool(self.cookie and (c.get("sessionid") or c.get("csrftoken")))

    def get_logged_in_uid(self) -> str:
        return parse_cookie_header(self.cookie).get("ds_user_id", "")

    @staticmethod
    def _needs_login(resp: Any) -> bool:
        url = str(getattr(resp, "url", "") or "")
        location = resp.headers.get("Location", "") if 300 <= resp.status_code < 400 else ""
        return resp.status_code == 401 or any(
            path in url or path in location for path in ("/accounts/login", "/challenge", "/checkpoint")
        )

    @staticmethod
    def _settings_viewer(html: str) -> dict:
        # PolarisViewer describes the signed-in user; other IDs on the page may be unrelated.
        for match in re.finditer(r'\[\s*"PolarisViewer"\s*,\s*\[\s*\]\s*,\s*', html):
            try:
                module, _ = json.JSONDecoder().raw_decode(html, match.end())
            except ValueError:
                continue
            viewer = module.get("data") if isinstance(module, dict) else None
            if isinstance(viewer, dict) and viewer.get("username") and viewer.get("id"):
                return viewer
        return {}

    def verify_auth(self) -> Dict[str, Any]:
        if not self.is_configured:
            return {"ok": False, "detail": "Chưa cấu hình Cookie Instagram (cần sessionid / csrftoken)."}
        c = parse_cookie_header(self.cookie)
        if not c.get("sessionid"):
            return {"ok": False, "auth_expired": True, "detail": "Thiếu sessionid trong Cookie Instagram."}
        try:
            for path, mode in (("/api/v1/accounts/current_user/?edit=true", "web_api"), ("/accounts/edit/", "html")):
                resp = self.session.get(
                    IG_BASE + path, headers=self._base_headers(mode=mode),
                    timeout=min(self.timeout, 15), allow_redirects=False,
                )
                if self._needs_login(resp):
                    return {"ok": False, "auth_expired": True, "detail": "Instagram yêu cầu đăng nhập hoặc xác minh."}
                if resp.status_code == 429:
                    return {"ok": False, "rate_limited": True, "detail": "Instagram đang giới hạn tốc độ (429)."}
                if 300 <= resp.status_code < 400:
                    continue
                if resp.status_code != 200:
                    return {"ok": False, "detail": f"Instagram trả HTTP {resp.status_code}."}
                if mode == "web_api":
                    try:
                        data = resp.json()
                    except ValueError:
                        continue
                    user = data.get("user") if isinstance(data, dict) and data.get("status") == "ok" else None
                else:
                    user = self._settings_viewer(resp.text)
                uid = str(user.get("pk") or user.get("id") or "") if isinstance(user, dict) else ""
                if not uid.isdecimal() or int(uid) == 0:
                    continue
                if c.get("ds_user_id") and c["ds_user_id"] != uid:
                    self._identity_conflict = "actor_mismatch"
                    return {"ok": False, "identity_mismatch": True,
                            "detail": "Danh tính Instagram trả về khác với tài khoản trong cookie. Cần kết nối lại."}
                if self._identity_conflict:
                    return {"ok": False, "identity_mismatch": True,
                            "detail": "Phiên đã bị cách ly vì danh tính không khớp. Cần kết nối lại."}
                self._absorb_response_cookies(resp)
                if self._identity_conflict:
                    return {"ok": False, "identity_mismatch": True,
                            "detail": "Phản hồi đổi danh tính cookie. Cần kết nối lại."}
                return {"ok": True, "detail": f"Cookie hợp lệ (ds_user_id: {uid})."}
            return {"ok": False, "detail": "Chưa xác nhận được danh tính; chưa thể kết luận cookie hết hạn."}
        except Exception as exc:
            return {"ok": False, "detail": f"Lỗi kết nối Instagram ({type(exc).__name__})."}

    def _absorb_response_cookies(self, resp: Any) -> None:
        if not self.cookie or resp.status_code != 200 or self._needs_login(resp):
            return
        try:
            hdrs = getattr(resp, "headers", None)
            if hdrs and hasattr(hdrs, "get"):
                claim = hdrs.get("x-ig-set-www-claim") or hdrs.get("X-IG-Set-WWW-Claim")
                if isinstance(claim, str) and claim.strip():
                    self._ig_www_claim = claim.strip()
            rc = getattr(resp, "cookies", None)
            if not rc or not hasattr(rc, "items"):
                return
            updates = {str(k): str(v) for k, v in rc.items() if k and v and str(v).lower() != "deleted"}
            uid = self.get_logged_in_uid()
            if uid and updates.get("ds_user_id", uid) != uid:
                # The transport may already have accepted Set-Cookie. Quarantine
                # the entire client, rather than using its possibly mixed jar.
                self._identity_conflict = "actor_mismatch"
                self._session_tokens = {}
                self._session_tokens_ts = 0.0
                return
            if updates:
                self.cookie = merge_cookie_headers(self.cookie, updates)
        except Exception:
            pass

    def _base_headers(self, referer: str = f"{IG_BASE}/", mode: str = "html") -> Dict[str, str]:
        c = parse_cookie_header(self.cookie)
        csrftoken = c.get("csrftoken", "")
        h = {
            "User-Agent": DEFAULT_UA,
            "Accept-Language": "vi,en-US;q=0.9,en;q=0.8",
            "Referer": referer,
            "Sec-Fetch-Site": "same-origin",
        }
        if not USING_CURL_CFFI:
            h["Accept-Encoding"] = "gzip, deflate"
        if self.cookie:
            h["Cookie"] = self.cookie
        if mode == "graphql":
            h.update({
                "Accept": "*/*",
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": IG_BASE,
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "x-asbd-id": IG_ASBD_ID,
                "x-csrftoken": csrftoken,
                "x-fb-friendly-name": "usePolarisFollowMutation",
                "x-ig-app-id": IG_APP_ID,
                "x-ig-www-claim": self._ig_www_claim or "0",
            })
        elif mode == "web_api":
            h.update({
                "Accept": "*/*",
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": IG_BASE,
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                "x-asbd-id": IG_ASBD_ID,
                "x-csrftoken": csrftoken,
                "x-ig-app-id": IG_APP_ID,
                "x-ig-www-claim": self._ig_www_claim or "0",
                "x-requested-with": "XMLHttpRequest",
            })
        else:
            h.update({
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
            })
        return h

    @staticmethod
    def _compute_jazoest(token: str) -> str:
        return f"2{sum(ord(ch) for ch in token)}" if token else "26291"

    def _graphql_tokens(self, html: str) -> Dict[str, str]:
        def value(pattern: str, default: str = "") -> str:
            match = re.search(pattern, html)
            return match.group(1) if match else default

        cookies = parse_cookie_header(self.cookie)
        fb_dtsg = value(r'\["DTSGInitialData",\[\],\{"token":"([^"]+)"') or value(r'"dtsg":\{"token":"([^"]+)"')
        csrf = value(r'"csrf_token":"([^"]+)"') or cookies.get("csrftoken", "")
        # Multiple conflicting actor identifiers are ambiguous, not a fallback.
        actors = set(re.findall(r'"(?:actorID|NON_FACEBOOK_USER_ID)":"(\d+)"', html))
        actor = next(iter(actors)) if len(actors) == 1 else ""
        return {
            "fb_dtsg": fb_dtsg,
            "lsd": value(r'\["LSD",\[\],\{"token":"([^"]+)"'),
            "csrftoken": csrf,
            "actor_id": actor or "0",
            "actor_source": "response" if actor else "unverified",
            "spin_r": value(r'"__spin_r":(\d+)', "1058357123"),
            "spin_b": value(r'"__spin_b":"([^"]+)"', "trunk"),
            "spin_t": value(r'"__spin_t":(\d+)', str(int(time.time()))),
            "hsi": value(r'"hsi":"([^"]+)"', "7717733061462376731"),
            "hs": value(r'"haste_session":"([^"]+)"', "20797.HYP:instagram_web_pkg.2.1...0"),
            "jazoest": value(r'jazoest=(\d+)') or value(r'"jazoest":"?(\d+)') or self._compute_jazoest(fb_dtsg or csrf),
            "nonce": value(r'"sjsNonce":"([^"]+)"'),
        }

    def _graphql_form(self, ctx: Dict[str, Any], name: str, doc_id: str, route: str, variables: Dict[str, Any]) -> Dict[str, str]:
        self._req_counter += 1
        return {
            "av": ctx["actor_id"],
            "__d": "www",
            "__user": "0",
            "__a": "1",
            "__req": format(self._req_counter, "x"),
            "__hs": ctx["hs"],
            "dpr": "1",
            "__ccg": "EXCELLENT",
            "__rev": ctx["spin_r"],
            "__hsi": ctx["hsi"],
            "__comet_req": "7",
            "fb_dtsg": ctx["fb_dtsg"],
            "jazoest": ctx["jazoest"],
            "lsd": ctx["lsd"],
            "__spin_r": ctx["spin_r"],
            "__spin_b": ctx["spin_b"],
            "__spin_t": ctx["spin_t"],
            "__crn": route,
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": name,
            "server_timestamps": "true",
            "variables": json.dumps(variables, separators=(",", ":")),
            "doc_id": doc_id,
        }

    def _lookup_user_id_fast(self, username: str, referer: str) -> str:
        key = username.lower()
        if key in self._uid_cache:
            return self._uid_cache[key]
        try:
            h = self._base_headers(referer=referer, mode="web_api")
            h.pop("Content-Type", None)
            r = self.session.get(
                f"{IG_BASE}/api/v1/users/web_profile_info/?username={urllib.parse.quote(username)}",
                headers=h,
                timeout=min(self.timeout, 12),
            )
            self._absorb_response_cookies(r)
            if r.status_code == 200:
                uid = str((((r.json().get("data") or {}).get("user") or {}).get("id")) or "")
                if uid:
                    self._uid_cache[key] = uid
                    return uid
        except Exception:
            pass
        return ""

    def _extract_profile_context(self, username: str, force_refresh: bool = False) -> Dict[str, Any]:
        profile_url = f"{IG_BASE}/{username}/"
        now = time.time()
        if not force_refresh and self._session_tokens and (now - self._session_tokens_ts) < 600:
            fast_uid = self._lookup_user_id_fast(username, profile_url)
            if fast_uid:
                ctx = dict(self._session_tokens)
                ctx["username"] = username
                ctx["profile_url"] = profile_url
                ctx["target_user_id"] = fast_uid
                return ctx

        self._diag("ig_context", target=username)
        try:
            resp = self.session.get(
                profile_url,
                headers=self._base_headers(referer=f"{IG_BASE}/", mode="html"),
                timeout=self.timeout,
                allow_redirects=True,
            )
            self._absorb_response_cookies(resp)
        except Exception as exc:
            self._diag("ig_context", code=type(exc).__name__)
            return {"ok": False, "error": f"Lỗi kết nối Instagram ({type(exc).__name__})."}

        self._diag("ig_context", status=resp.status_code)
        if self._identity_conflict:
            return self._identity_failure("")
        if resp.status_code == 404:
            self._diag("ig_context", code="not_found")
            return {"ok": False, "not_found": True, "error": f"Tài khoản IG @{username} không tồn tại (404)."}
        if resp.status_code == 429:
            self._diag("ig_context", code="rate_limited")
            return {"ok": False, "rate_limited": True, "error": "Instagram giới hạn tốc độ (429)."}
        if self._needs_login(resp):
            self._session_tokens = {}
            self._diag("ig_context", code="auth_expired")
            return {"ok": False, "auth_expired": True, "error": f"Cookie Instagram bị từ chối (HTTP {resp.status_code})."}
        if resp.status_code != 200:
            self._diag("ig_context", code=f"http_{resp.status_code}")
            return {"ok": False, "error": f"Instagram trả HTTP {resp.status_code} khi mở @{username}."}

        html_txt = resp.text or ""

        def find_pat(pat: str, default: str = "") -> str:
            m = re.search(pat, html_txt)
            return m.group(1) if m else default

        target_user_id = (
            find_pat(r'"profile_id":"(\d+)"')
            or find_pat(r'"page_id":"profilePage_(\d+)"')
            or find_pat(r'"props":\{"id":"(\d+)"')
            or find_pat(r'"container_id":"(\d+)"')
            or self._lookup_user_id_fast(username, profile_url)
        )
        if not target_user_id:
            low_html = html_txt.lower()
            if any(marker in low_html for marker in (
                "sorry, this page isn't available",
                "the link you followed may be broken",
                "trang này hiện không khả dụng",
            )):
                self._diag("ig_context", code="target_unavailable")
                return {"ok": False, "not_found": True, "error": f"Tài khoản IG @{username} không tồn tại hoặc đã bị khóa."}
            self._diag("ig_context", code="missing_target_id")
            return {"ok": False, "error": f"Không lấy được user_id của @{username}."}
        self._uid_cache[username.lower()] = target_user_id

        tokens = self._graphql_tokens(html_txt)
        if not tokens["fb_dtsg"]:
            self._diag("ig_context", code="missing_fb_dtsg")
            return {"ok": False, "error": "Trang Instagram không cung cấp token phiên để Follow. Kiểm tra lại cookie và kết nối."}

        if failure := self._identity_failure(tokens["actor_id"], observed=tokens.get("actor_source") == "response"):
            return failure
        self._diag("ig_context", status=200, code="ok")

        base_tokens = dict(tokens, ok=True, lsd=tokens["lsd"] or "gqT7CsO0GQv0OewJfbPtgv")
        self._session_tokens = dict(base_tokens)
        self._session_tokens_ts = time.time()
        ctx = dict(base_tokens)
        ctx.update({"username": username, "profile_url": profile_url, "target_user_id": target_user_id})
        return ctx

    def follow_target(self, target_url: str, fallback_target: str = "") -> Dict[str, Any]:
        clean_user = extract_instagram_username(target_url, fallback_target)
        if not clean_user:
            return {"ok": False, "error": f"Không tách được username IG từ '{target_url or fallback_target}'."}
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Thiếu Cookie Instagram."}

        if self._identity_conflict:
            return self._identity_failure("")
        for attempt in range(2):
            used_cache = bool(self._session_tokens and attempt == 0)
            ctx = self._extract_profile_context(clean_user, force_refresh=(attempt == 1))
            if not ctx.get("ok"):
                return ctx
            if failure := self._identity_failure(ctx.get("actor_id", ""), observed=ctx.get("actor_source") == "response"):
                return failure

            form_data = self._graphql_form(
                ctx, "usePolarisFollowMutation", IG_FOLLOW_DOC_ID, "comet.igweb.PolarisProfilePostsTabRoute",
                {
                    "target_user_id": str(ctx["target_user_id"]),
                    "container_module": "profile",
                    "nav_chain": "PolarisProfilePostsTabRoot:profilePage:1:via_cold_start",
                },
            )
            headers = self._base_headers(referer=ctx["profile_url"], mode="graphql")
            headers["x-csrftoken"] = ctx["csrftoken"]
            headers["x-fb-lsd"] = ctx["lsd"]

            self._diag("ig_action", target=clean_user)
            try:
                resp = self.session.post(f"{IG_BASE}/api/graphql", headers=headers, data=form_data, timeout=self.timeout)
                self._absorb_response_cookies(resp)
            except Exception as exc:
                self._diag("ig_action", code=type(exc).__name__)
                return {"ok": False, "error": f"Lỗi gửi Follow IG ({type(exc).__name__})."}

            self._diag("ig_action", status=resp.status_code)
            if self._identity_conflict:
                failure = self._identity_failure("")
                self._diag("ig_action", code=failure["error_code"])
                return failure
            if resp.status_code == 429:
                self._diag("ig_action", code="rate_limited")
                return {"ok": False, "rate_limited": True, "error": "Instagram giới hạn tốc độ Follow (429)."}
            if self._needs_login(resp):
                self._session_tokens = {}
                self._diag("ig_action", code="auth_expired")
                return {"ok": False, "auth_expired": True, "error": "Instagram yêu cầu đăng nhập hoặc xác minh lại."}
            if resp.status_code in (400, 403) and used_cache and attempt == 0:
                self._session_tokens = {}
                continue
            if resp.status_code != 200:
                self._session_tokens = {}
                self._diag("ig_action", code=f"http_{resp.status_code}")
                return {
                    "ok": False,
                    "error": f"Instagram GraphQL trả HTTP {resp.status_code}",
                }

            raw_txt = resp.text or ""
            if raw_txt.startswith("for (;;);"):
                raw_txt = raw_txt[len("for (;;);"):]
            try:
                res_json = json.loads(raw_txt)
            except Exception:
                self._diag("ig_action", code="invalid_json")
                return {"ok": False, "error": "Phản hồi Follow IG không phải JSON hợp lệ."}

            if res_json.get("errors"):
                failure = self._mutation_error("Follow", res_json["errors"])
                err_low = failure["error"].lower()
                if failure["auth_expired"] or failure["rate_limited"] or failure["field_exception"]:
                    self._diag("ig_action", code=failure["error_code"])
                    return failure
                if used_cache and attempt == 0 and any(k in err_low for k in ("token", "csrf", "dtsg", "lsd", "stale")):
                    self._session_tokens = {}
                    continue
                self._diag("ig_action", code=failure["error_code"])
                return failure

            node = (res_json.get("data") or {}).get("xdt_create_friendship") or {}
            fst = node.get("friendship_status") or {}
            if fst.get("following") or fst.get("outgoing_request"):
                self._diag("ig_action", code="ok")
                return {"ok": True, "action": "follow", "target": node.get("username") or clean_user}
            self._diag("ig_action", code="not_confirmed")
            return {"ok": False, "error": "Instagram không xác nhận trạng thái following=true."}

        return {"ok": False, "error": f"Không thể Follow @{clean_user}."}

    @staticmethod
    def _find_post_media(html: str, shortcode: str, media_id: str) -> Dict[str, Any]:
        # Trang có thể chứa đề xuất hoặc nội dung liên quan; chỉ dùng dữ liệu của đúng bài.
        for script in re.finditer(r'<script\b[^>]*>(.*?)</script\s*>', html, flags=re.I | re.S):
            text = script.group(1)
            if shortcode not in text or media_id not in text:
                continue
            try:
                pending = [json.loads(text)]
            except (ValueError, RecursionError):
                continue
            while pending:
                node = pending.pop()
                if isinstance(node, dict):
                    node_id = str(node.get("pk") or node.get("id") or "").split("_", 1)[0]
                    if node_id == media_id and (node.get("code") or node.get("shortcode")) == shortcode:
                        if node.get("organic_tracking_token") or node.get("has_liked") is True:
                            return node
                    pending.extend(node.values())
                elif isinstance(node, list):
                    pending.extend(node)
        return {}

    @staticmethod
    def _mutation_error(action: str, errors: Any) -> Dict[str, Any]:
        entries = errors if isinstance(errors, list) else [errors]
        messages = [str(entry.get("message") or "") if isinstance(entry, dict) else str(entry)
                    for entry in entries]
        detail = "; ".join(filter(None, messages)) or "GraphQL error"
        low = detail.lower()
        first = entries[0] if entries else {}
        code = str(first.get("code") or "") if isinstance(first, dict) else ""
        if not code:
            if "field_exception" in low:
                code = "field_exception"
            elif any(k in low for k in ("login_required", "checkpoint", "not logged in")):
                code = "login_required"
            elif any(k in low for k in ("feedback_required", "rate limit", "try again later", "please wait")):
                code = "rate_limited"
            else:
                code = "graphql_error"
        return {
            "ok": False,
            "error_code": code,
            "auth_expired": any(k in low for k in ("login_required", "checkpoint", "not logged in")),
            "rate_limited": any(k in low for k in ("feedback_required", "rate limit", "try again later", "please wait")),
            "field_exception": "field_exception" in low,
            "error": f"Instagram từ chối {action}: {detail[:160]}",
        }

    @staticmethod
    def _like_http_error(response: Any, step: str) -> Optional[Dict[str, Any]]:
        if InstagramWebClient._needs_login(response):
            return {"ok": False, "auth_expired": True, "error_code": "auth_expired",
                    "error": "Cookie Instagram bị từ chối hoặc cần xác minh đăng nhập."}
        if response.status_code == 429:
            return {"ok": False, "rate_limited": True, "error_code": "rate_limited",
                    "error": "Instagram giới hạn tốc độ Like (429)."}
        if response.status_code != 200:
            return {"ok": False, "error_code": f"http_{response.status_code}",
                    "error": f"Instagram trả HTTP {response.status_code} khi {step}."}
        return None

    def like_post(self, post_url: str) -> Dict[str, Any]:
        """Thả tim bài viết hoặc Reel qua Instagram Web GraphQL."""
        if not self.is_configured:
            return {"ok": False, "auth_expired": True, "error": "Thiếu Cookie Instagram."}

        if self._identity_conflict:
            return self._identity_failure("")
        target = (post_url or "").strip()
        try:
            parsed = urllib.parse.urlsplit(target)
        except ValueError:
            return {"ok": False, "error": "Link bài viết Instagram không hợp lệ."}
        if parsed.netloc and parsed.hostname not in {"instagram.com", "www.instagram.com", "m.instagram.com"}:
            return {"ok": False, "error": "Link Like phải thuộc Instagram."}
        shortcode = extract_instagram_shortcode(parsed.path)
        if not shortcode:
            return {"ok": False, "error": "Không tìm thấy mã bài viết trong link Instagram."}
        media_id = shortcode_to_media_id(shortcode)
        url = f"{IG_BASE}/p/{shortcode}/"

        self._diag("ig_context", target=shortcode)
        try:
            page = self.session.get(url, headers=self._base_headers(), timeout=self.timeout, allow_redirects=True)
            self._absorb_response_cookies(page)
        except Exception as exc:
            self._diag("ig_context", code=type(exc).__name__)
            return {"ok": False, "error": f"Lỗi kết nối khi mở bài Instagram ({type(exc).__name__})."}
        self._diag("ig_context", status=page.status_code)
        if page.status_code == 404:
            self._diag("ig_context", code="not_found")
            return {"ok": False, "not_found": True, "error": "Bài viết Instagram không tồn tại (404)."}
        if error := self._like_http_error(page, "mở bài viết"):
            self._diag("ig_context", code=error.get("error_code"))
            return error

        html = page.text or ""
        media = self._find_post_media(html, shortcode, media_id)
        if not media and any(marker in html.lower() for marker in (
            "sorry, this page isn't available", "the link you followed may be broken", "trang này hiện không khả dụng",
        )):
            return {"ok": False, "not_found": True, "error": "Bài viết Instagram không khả dụng."}

        success = {"ok": True, "action": "like", "target": shortcode, "media_id": media_id}
        if self._identity_conflict:
            return self._identity_failure("")
        already_liked = media.get("has_liked") is True
        tracking_token = media.get("organic_tracking_token")
        if not already_liked and (not isinstance(tracking_token, str) or not tracking_token):
            self._diag("ig_context", code="missing_like_data")
            return {"ok": False, "error_code": "missing_like_data",
                    "error": f"Không tìm thấy dữ liệu Like cho đúng bài Instagram ({shortcode})."}
        ctx = self._graphql_tokens(html)
        if failure := self._identity_failure(ctx["actor_id"], observed=ctx.get("actor_source") == "response"):
            return failure
        if already_liked:
            return dict(success, via="already_liked")
        if not all(ctx[k] for k in ("fb_dtsg", "lsd", "csrftoken", "nonce")) or ctx["actor_id"] == "0":
            self._diag("ig_context", code="missing_session_tokens")
            return {"ok": False, "error": "Không lấy được thông tin phiên Instagram để gửi Like. Kiểm tra lại cookie."}
        self._diag("ig_context", status=200, code="ok")

        form = self._graphql_form(
            ctx, IG_LIKE_MUTATION, IG_LIKE_DOC_ID, "comet.igweb.PolarisDesktopPostRoute",
            {
                "include_hidden_likes_string_variant": True,
                "input": {
                    "actor_id": ctx["actor_id"],
                    "client_mutation_id": str(self._req_counter + 1),
                    "container_module": "single_post",
                    "media_id": media_id,
                    "tracking_token": tracking_token,
                },
            },
        )
        referer = str(getattr(page, "url", "") or url)
        headers = self._base_headers(referer=referer, mode="graphql")
        headers.update({
            "x-csrftoken": ctx["csrftoken"],
            "x-fb-entry-nonce": ctx["nonce"],
            "x-fb-friendly-name": IG_LIKE_MUTATION,
            "x-fb-lsd": ctx["lsd"],
        })
        self._diag("ig_action", target=shortcode)
        try:
            response = self.session.post(
                f"{IG_BASE}/api/graphql", headers=headers, data=form, timeout=self.timeout, allow_redirects=False,
            )
            self._absorb_response_cookies(response)
        except Exception as exc:
            self._diag("ig_action", code=type(exc).__name__)
            return {"ok": False, "error": f"Lỗi kết nối khi gửi Like Instagram ({type(exc).__name__})."}
        self._diag("ig_action", status=response.status_code)
        if self._identity_conflict:
            failure = self._identity_failure("")
            self._diag("ig_action", code=failure["error_code"])
            return failure
        if error := self._like_http_error(response, "gửi Like qua GraphQL"):
            self._diag("ig_action", code=error.get("error_code"))
            return error
        try:
            result = json.loads((response.text or "").lstrip().removeprefix("for (;;);"))
        except ValueError:
            self._diag("ig_action", code="invalid_json")
            return {"ok": False, "error": "Phản hồi Like Instagram không phải JSON hợp lệ."}
        if not isinstance(result, dict):
            self._diag("ig_action", code="invalid_payload")
            return {"ok": False, "error": "Phản hồi Like Instagram không đúng định dạng."}

        errors = result.get("errors")
        if errors:
            failure = self._mutation_error("Like", errors)
            self._diag("ig_action", code=failure["error_code"])
            return failure
        data = result.get("data")
        mutation = data.get("xig_media_like") if isinstance(data, dict) else None
        liked = mutation.get("media") if isinstance(mutation, dict) else None
        if isinstance(liked, dict) and liked.get("has_liked") is True and str(liked.get("id", "")).split("_", 1)[0] == media_id:
            self._diag("ig_action", code="ok")
            return dict(success, via="graphql")
        self._diag("ig_action", code="not_confirmed")
        return {"ok": False, "error": f"Instagram chưa xác nhận đã Like đúng bài ({shortcode})."}

    def execute_action(self, action: str, target_url: str, fallback_target: str = "") -> Dict[str, Any]:
        act = (action or "").strip().lower()
        if act == "follow":
            return self.follow_target(target_url, fallback_target)
        if act in {"like", "tym"}:
            return self.like_post(target_url or fallback_target)
        return {"ok": False, "error": f"Chưa hỗ trợ tự động hành động IG '{act}'."}
